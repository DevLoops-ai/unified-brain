#!/usr/bin/env python3
"""A fixed check after the writer's answer: the repository's own tests.

For each task of a finished swebench_pro_run.py run that did not pass:

  1. a clean copy of the task's repository; the writer's saved patch on it
  2. a rule picks the tests ALREADY IN THE REPOSITORY that touch the files
     the patch changed: a test file named after a changed file, or one
     that imports it. No model chooses anything.
  3. those tests are run in the task's image twice: on the clean code and
     with the patch. Only a test that passed before and does not pass
     after is reported: the patch broke it.
  4. a compile check: does every changed file still parse
  5. when a test broke or a file stopped parsing, the writer gets turn 2.
     Then both checks again, and turn 3 (the last) if something still
     fails. Then the benchmark's own judge.

Every repair turn is one fresh message: the task, the evidence of turn 1,
the diff as it stands, the latest report, and what the writer said in its
previous turn without the edit blocks. No history.

In turn 2 the writer may also name code it needs and was not shown
(NEED: a file path, or a few words). A path gives the whole file; anything
else is a question to the evidence engine (the rogue-protector service,
which must be running). The code comes in turn 3. One request, no loop.

The hidden tests are never mounted, shown or run before the judging. The
command that runs tests in an image is the benchmark's own run_script.sh;
which tests it is given is decided by the rule in step 2.

  python3 test_check_run.py --dry              # only show which tests the rule picks
  python3 test_check_run.py                    # the whole check
"""
import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid

from rp_agent.frame import swebench_pro_run as run
from rp_agent.frame import discovered_tests

CODE = (".py", ".js", ".jsx", ".ts", ".tsx")
# what counts as a test file: the benchmark's own rule (tests/test.sh)
CODE_DIRS = {"tests", "test", "__tests__", "spec", "specs"}
DATA_DIRS = {"testdata", "test_data", "fixtures", "fixture", "mocks", "mock",
             "__snapshots__"}


def is_test_code(p):
    segs = p.split("/")
    parents, b = segs[:-1], segs[-1]
    if any(s in DATA_DIRS for s in parents):
        return False
    if any(s in CODE_DIRS for s in parents):
        return True
    if b == "conftest.py":
        return True
    return bool(re.search(r"_test\.(go|py|js|jsx|ts|tsx)$", b)
                or re.search(r"^test_.*\.py$", b)
                or re.search(r"\.(test|spec)\.(js|jsx|ts|tsx)$", b))


def bare(name):
    """A file name without its extension and without the words and marks
    that only say "this is a test": test_utils.py, utils.test.ts,
    UtilsTest.ts and utils-spec.js all give `utils`."""
    stem = re.sub(r"\.(py|jsx?|tsx?)$", "", name)
    stem = re.sub(r"(?i)^tests?[_.-]", "", stem)                # test_utils
    stem = re.sub(r"(?i)[_.-](tests?|specs?)$", "", stem)       # utils.test
    stem = re.sub(r"(?<=[a-z0-9])(Tests?|Specs?)$", "", stem)   # UtilsTest
    return stem.lower()


def imports(text, path):
    """Does a test's text import the source file at `path`?"""
    no_ext = re.sub(r"\.(py|jsx?|tsx?)$", "", path)
    parts = no_ext.split("/")
    if parts[-1] in ("index", "__init__") and len(parts) > 1:
        parts = parts[:-1]
    stem = parts[-1]
    if path.endswith(".py"):
        # import a.b.mod  /  from a.b.mod import x  (any tail of the path
        # with two names or more), or  from a.b import mod
        for i in range(len(parts) - 1):
            dotted = ".".join(parts[i:])
            if re.search(r"(?<![\w.])" + re.escape(dotted) + r"(?!\w)", text):
                return True
        if len(parts) > 1:
            return bool(re.search(
                r"from\s+[\w.]*\b" + re.escape(parts[-2])
                + r"\s+import\s+[^\n]*\b" + re.escape(stem) + r"\b", text))
        return bool(re.search(r"^\s*(import|from)\s+" + re.escape(stem) + r"\b",
                              text, re.M))
    # import … from "…/stem"   /   require("…/stem.js")
    return bool(re.search(r"""['"][^'"\n]*[/]""" + re.escape(stem)
                          + r"""(\.(js|jsx|ts|tsx))?['"]""", text))


def affected_tests(repo, changed):
    """The tests already in the repository that touch the changed files:
    named after one of them, or importing one of them. Sorted."""
    tracked = run.sh(["git", "-C", repo, "ls-files"]).stdout.splitlines()
    # for Python, only files pytest itself takes as tests (test_*.py or
    # *_test.py): a conftest.py or a helper in the tests folder is not one
    tests = [p for p in tracked if p.endswith(CODE) and is_test_code(p)
             and (not p.endswith(".py")
                  or re.search(r"(^|/)(test_[^/]*|[^/]*_test)\.py$", p))]
    sources = [c for c in changed if c.endswith(CODE) and not is_test_code(c)]
    picked = {c for c in changed if c in tests}      # a test the patch edited
    # a test can only touch a source file of its own language: a Python
    # test does not import a .js file, and the other way round
    family = lambda p: "py" if p.endswith(".py") else "js"
    for t in tests:
        if t in picked:
            continue
        same = [c for c in sources if family(c) == family(t)]
        if not same:
            continue
        if bare(os.path.basename(t)) in {bare(os.path.basename(c)) for c in same}:
            picked.add(t)
            continue
        text = run.read(os.path.join(repo, t))
        if any(imports(text, c) for c in same):
            picked.add(t)
    return sorted(picked)


# ── reading a test run ────────────────────────────────────────────────────────

def mocha_name(t, own=None):
    """The name of a test in mocha's JSON report: its full title. The title
    does not say which file the test is in; the report's "file" field does.
    A test of the own test file is named  file::title , so that it is told
    apart from a test of the repository, also from one with the same title."""
    title = t.get("fullTitle")
    f = str(t.get("file") or "")
    if title and own and (f == own or f.endswith("/" + own)) \
            and not title.startswith(own + "::"):
        return f"{own}::{title}"
    return title


def read_results(out, own=None):
    """{test: "pass" | "fail"} from the output of pytest -v, of mocha with
    its JSON reporter, or of jest --verbose. Empty when none is found.
    `own`: the path of the own test file (see mocha_name)."""
    res = {}
    # mocha --reporter=json: one JSON object with "passes" and "failures"
    for m in re.finditer(r'\{\s*"stats"\s*:', out):
        try:
            got, _ = json.JSONDecoder().raw_decode(out[m.start():])
        except ValueError:
            continue
        for key, word in (("passes", "pass"), ("failures", "fail")):
            for t in got.get(key) or []:
                if t.get("fullTitle"):
                    res[mocha_name(t, own)] = word
    if res:
        return res
    # pytest:  path::name PASSED   |   [gw0] [ 5%] PASSED path::name   |
    #          FAILED path::name - reason   (the summary at the end)
    for name, word in re.findall(
            r"^(\S+::\S[^\n]*?)\s+(PASSED|FAILED|ERROR)\b", out, re.M):
        res[name.strip()] = "pass" if word == "PASSED" else "fail"
    for word, name in re.findall(
            r"(?:^|\]\s)(PASSED|FAILED|ERROR)\s+(\S+(?:::\S+)+|\S+\.py)", out, re.M):
        res[name.strip()] = "pass" if word == "PASSED" else "fail"
    if res:
        return res
    return jest_results(out, own)


def jest_results(out, own=None):
    """{test: "pass" | "fail"} from jest: from its JSON report when the run
    printed one (jest --json), else from the lines of jest --verbose.
    A test is named  file > Describe › Inner › test , as jest names it over
    its failure blocks: two tests with the same title in two describe blocks
    are two tests. A file is named by itself only when jest listed no test
    of it (the file could not be loaded, or the run was not verbose)."""
    res, suites, listed = {}, {}, set()

    def put(file, titles, word):
        name = f"{file} > " + " › ".join(titles)
        if res.get(name) != "fail":       # the same name twice: a failure stays
            res[name] = word
        listed.add(file)

    lines = out.splitlines()
    heads = [m.group(1) for m in (re.match(r"^\s*(?:PASS|FAIL)\s+(\S+)", l)
                                  for l in lines) if m]
    # jest --json: one JSON object with "testResults". It names a file by
    # its full path; the PASS|FAIL lines name it from the repository's root
    for m in re.finditer(r'\{\s*"numFailedTestSuites"\s*:', out):
        try:
            got, _ = json.JSONDecoder().raw_decode(out[m.start():])
        except ValueError:
            continue
        for suite in got.get("testResults") or []:
            full = str(suite.get("name") or "")
            file = next((f for f in heads + ([own] if own else [])
                         if full == f or full.endswith("/" + f)), full)
            suites[file] = "pass" if suite.get("status") == "passed" else "fail"
            for a in suite.get("assertionResults") or []:
                if a.get("status") in ("passed", "failed"):
                    put(file, list(a.get("ancestorTitles") or [])
                        + [str(a.get("title") or "")],
                        "pass" if a["status"] == "passed" else "fail")
    if not suites:
        # jest --verbose:  PASS|FAIL file , then a tree: a describe block
        # is a line, its tests are under it, two spaces further in, as
        # ✓ name (5 ms)  /  ✕ name
        file, stack, tree = None, [], False
        for line in lines:
            m = re.match(r"^\s*(PASS|FAIL)\s+(\S+)", line)
            if m:
                file, stack, tree = m.group(2), [], True
                if suites.get(file) != "fail":
                    suites[file] = "pass" if m.group(1) == "PASS" else "fail"
                continue
            text = line.strip()
            if not tree or not text:
                continue
            indent = len(line) - len(line.lstrip())
            if text.startswith("●") or indent == 0:
                # the tree of a file ends where its failure blocks start
                tree = text == "● Console"
                continue
            while stack and stack[-1][0] >= indent:
                stack.pop()
            m = re.match(r"^([✓✔√✕✗×])\s+(.*?)(\s+\(\d+(\.\d+)?\s*m?s\))?$", text)
            if m:
                put(file, [t for _, t in stack] + [m.group(2)],
                    "pass" if m.group(1) in "✓✔√" else "fail")
            else:
                stack.append((indent, text))
    for file, word in suites.items():
        if file not in listed:
            res[file] = word
    return res


def same_failures(items):
    """items: [(test, text, key, line)] — the block a runner printed for a
    failed test, a key that says where and how it failed (None when that
    cannot be read), and its error in one line. Tests with the same key
    failed on the same line of code with the same kind of error: the block
    of the first is kept whole, and the others are listed under it by name
    with their one-line error. Nothing is left out by size."""
    groups = {}
    for n, item in enumerate(items):
        groups.setdefault(item[2] if item[2] is not None else ("alone", n),
                          []).append(item)
    parts = []
    for members in groups.values():
        parts.append(members[0][1])
        if len(members) > 1:
            parts.append(
                f"The same failure (the same line of code and the same kind "
                f"of error) in {len(members) - 1} more test(s). Each with "
                f"the first line of its error:\n" + "\n".join(
                    f"- {t}" + (f": {line}" if line else "")
                    for t, _, _, line in members[1:]))
    return "\n\n".join(parts)


def pytest_key(text):
    """(file, line, kind of error) of a pytest block, and its first E line."""
    e = re.findall(r"^E\s+(\S.*)$", text, re.M)
    line = e[0].strip() if e else ""
    end = re.findall(r"^(\S+):(\d+): ([A-Za-z_][\w.]*)\s*$", text, re.M)
    if end:
        return end[-1], line
    frames = re.findall(r"^(\S+):(\d+): in ", text, re.M)
    kind = re.match(r"[A-Za-z_][\w.]*", line)
    if frames:
        return frames[-1] + (kind.group(0) if kind else "",), line
    return None, line


def stack_key(text, message):
    """(file, line, kind of error) of a JavaScript failure: the first frame
    of its stack, and the error's class when the message starts with one."""
    at = re.search(r"^\s*at .*?\(?([^\s()]+):(\d+):\d+\)?\s*$", text, re.M)
    kind = re.match(r"\s*([A-Za-z_]\w*Error)\b", message or "")
    return ((at.group(1), at.group(2), kind.group(1) if kind else "")
            if at else None)


def failure_text(out, broke, own=None):
    """What the test run printed about the tests in `broke`, and only about
    them: each runner prints one block per failed test, with the test's
    name on top. Tests that failed in the same way are told once (see
    same_failures). When no block has their name: their lines of the
    summary, or nothing. Never the whole log."""
    wanted = set(broke)
    # mocha --reporter=json: the entries of "failures"
    for m in re.finditer(r'\{\s*"stats"\s*:', out):
        try:
            got, _ = json.JSONDecoder().raw_decode(out[m.start():])
        except ValueError:
            continue
        items = []
        for t in got.get("failures") or []:
            name = mocha_name(t, own)
            if name in wanted:
                err = t.get("err") or {}
                msg = str(err.get("message") or "")
                text = f"{name}\n{msg}\n{err.get('stack', '')}".rstrip()
                items.append((name, text,
                              stack_key(str(err.get("stack") or ""), msg),
                              msg.strip().split("\n")[0]))
        if items:
            return same_failures(items)
    lines = out.splitlines()
    blocks, keep = [], False          # the kept blocks, each a list of lines
    # pytest: blocks under  ____ Class.test_name[param] ____
    heads, files = set(), set()
    for n in wanted:
        bits = n.split("::")
        files.add(bits[0])
        if len(bits) > 1:
            heads.add(".".join(bits[1:]))
    if any(re.match(r"^=+ (FAILURES|ERRORS) =+\s*$", l) for l in lines):
        titles = []
        for l in lines:
            if re.match(r"^=+ .* =+\s*$", l):
                keep = False
                continue
            m = re.match(r"^_{3,} (.+?) _{3,}\s*$", l)
            if m:
                h = m.group(1)
                keep = (h in heads or any(h.endswith(" " + x) for x in heads)
                        or any(f in h for f in files))
                if keep:
                    blocks.append([])
                    titles.append(h)
            if keep:
                blocks[-1].append(l)
        summary = list(dict.fromkeys(
            l for l in lines if re.match(r"^(FAILED|ERROR) ", l)
            and any(n in l for n in wanted)))
        if blocks:
            # several workers print the same block: each is kept once
            texts = list(dict.fromkeys(
                (h, "\n".join(b).rstrip()) for h, b in zip(titles, blocks)))
            return same_failures([(h, text) + pytest_key(text)
                                  for h, text in texts])
        return "\n".join(summary)
    # jest: after  FAIL file , blocks under  ● Describe › test name
    file, seen, titles = None, set(), []
    for l in lines:
        m = re.match(r"^\s*(PASS|FAIL)\s+(\S+)", l)
        if m:
            file, keep = m.group(2), False
            continue
        if re.match(r"^(Test Suites|Tests|Snapshots|Time):", l) \
                or l.startswith("Summary of all failing tests"):
            keep = False
            continue
        m = re.match(r"^\s*●\s+(.*?)\s*$", l)
        if m:
            title = m.group(1)
            last = title.split(" › ")[-1]
            keep = (f"{file} > {last}" in wanted or f"{file} > {title}" in wanted
                    or ("Test suite failed to run" in title
                        and any(n == file or n.startswith(f"{file} > ")
                                for n in wanted)))
            if keep:
                blocks.append([f"{file}"])
                titles.append(f"{file} > {title}")
        if keep:
            blocks[-1].append(l)
    items = []
    for title, b in zip(titles, blocks):
        text = "\n".join(b).rstrip()
        if text in seen:               # jest prints the failures again at the end
            continue
        seen.add(text)
        said = [x.strip() for x in b[2:] if x.strip()]
        message = said[0] if said else ""
        items.append((title, text, stack_key(text, message), message))
    return same_failures(items)


def test_details(before, after, out, broke, own=None):
    """What the writer is told about the tests in `broke`.
    A test that failed (or whose whole file failed to load): what the run
    printed about it. A test that is simply not in the results any more
    (it did not pass, and no failure was printed for it): its name, said
    as that, next to the tests of the same file that are new in the
    results, because a test's name can be built from values in the code."""
    file_of = lambda n: n.split("::")[0].split(" > ")[0]
    failed = [n for n in broke
              if after.get(n) == "fail" or after.get(file_of(n)) == "fail"]
    gone = [n for n in broke if n not in failed]
    parts = []
    if failed:
        parts.append(failure_text(out, failed, own)
                     or "(The test run printed no separate report for: "
                        + ", ".join(failed) + ")")
    if gone:
        files = {file_of(n) for n in gone}
        new = sorted(n for n in after if n not in before and file_of(n) in files
                     and n not in files)
        parts.append(
            "These tests are not in the results of the run on your code. "
            "They did not pass, and the run printed no failure for them. A "
            "test leaves the results like this when its name is built from "
            "values in the code and those values changed, or when it is now "
            "skipped:\n" + "\n".join("- " + n for n in gone)
            + ("\n\nTests of the same files that are in the results now and "
               "were not there on the original code:\n"
               + "\n".join(f"- {n} ({after[n]})" for n in new) if new else ""))
    return "\n\n".join(parts)


def worth_running_again(tests, before):
    """(the test files to run again on the changed code, those left out).
    A test file is left out when the run on the original code gave results
    for it and none of its tests passed: a test that did not pass before
    the change cannot be broken by it, so running it again says nothing.
    `before` is what read_results gave for the run on the original code.
    When a test that passed cannot be matched to a file of `tests`, it is
    not known which file it is in, and nothing is left out."""
    file_of = lambda n: n.split("::")[0].split(" > ")[0]
    # a runner may name a file from another folder than the repository's
    same = lambda g, t: g == t or g.endswith("/" + t) or t.endswith("/" + g)
    passed = {}            # file, as the runner names it -> did any test pass
    for name, result in before.items():
        g = file_of(name)
        passed[g] = passed.get(g, False) or result == "pass"
    if any(ok and not any(same(g, t) for t in tests)
           for g, ok in passed.items()):
        return list(tests), []
    again, left_out = [], []
    for t in tests:
        seen = [ok for g, ok in passed.items() if same(g, t)]
        (left_out if seen and not any(seen) else again).append(t)
    return again, left_out


def run_tests(args, task, files, patch_file, log_file, limit=None):
    """The benchmark's own test command on the given test files, in a
    fresh container; with `patch_file`, after applying it the way the judge
    does. Only run_script.sh is taken from the benchmark: no hidden test,
    no list of graded tests."""
    script = os.path.realpath(os.path.join(args.bench, "v2", "tasks", task,
                                           "tests", "run_script.sh"))
    name = "sbp-" + uuid.uuid4().hex[:12]
    cmd = "cd /app 2>/dev/null || cd /testbed; "
    mounts = ["-v", f"{script}:/tmp/run_script.sh:ro"]
    if patch_file:
        mounts += ["-v", f"{os.path.realpath(patch_file)}:/tmp/replay.patch:ro"]
        cmd += ("git apply --verbose /tmp/replay.patch || "
                "git apply --3way /tmp/replay.patch || "
                "patch --fuzz=3 -p1 -i /tmp/replay.patch; ")
    # with no test files, the benchmark's script runs the whole suite
    cmd += "bash /tmp/run_script.sh" + (" '" + ",".join(files) + "'" if files else "")
    t0 = time.time()
    try:
        r = run.sh(["docker", "run", "--rm", "--name", name, "--platform",
                    "linux/amd64", "--entrypoint", "bash"] + mounts
                   + [run.IMAGE + task, "-c", cmd],
                   timeout=min(run.verifier_timeout(args.bench, task),
                               max(1, limit) if limit is not None else 1e9))
        # without the colour codes of the terminal: they sit between the
        # words that read_results and failure_text look for
        out = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", r.stdout + "\n" + r.stderr)
    except subprocess.TimeoutExpired:
        run.sh(["docker", "kill", name])
        out = "TIMEOUT"
    run.write(log_file, out)
    return out, round(time.time() - t0, 1)


# ── the compile check ─────────────────────────────────────────────────────────
# Does every changed file still parse? Python files with the image's own
# Python (and, when the image has pyflakes, a name that is used but exists
# nowhere); JavaScript and TypeScript files with the TypeScript the repository
# itself has installed (its parser only: this finds a broken bracket, a
# stray character, a half-written statement; it does not check types), or
# with `node --check` for plain .js when the repository has no TypeScript.
# Run on the clean code and on the patched code in one container; only a
# message that is new with the patch is reported.

CHECK_PY = r"""
import ast, sys
for f in open('/tmp/rpcheck/files.txt').read().split('\n'):
    if not f.endswith('.py'):
        continue
    try:
        src = open(f, encoding='utf-8').read()
    except OSError:
        continue
    try:
        tree = ast.parse(src, f)
    except SyntaxError as e:
        print('COMPILE\t%s\t%s\t%s' % (f, e.lineno or 0, e.msg))
        continue
    # a name of the module that a function also binds itself, further down
    # (for example `import email.policy` inside it): Python then takes
    # every use of that name in the function as local, and a use above the
    # binding fails when it runs (UnboundLocalError)
    top = set()
    for n in tree.body:
        for x in ast.walk(n) if isinstance(n, (ast.Import, ast.ImportFrom, ast.Assign)) else []:
            if isinstance(x, ast.alias):
                top.add((x.asname or x.name).split('.')[0])
            elif isinstance(x, ast.Name) and isinstance(x.ctx, ast.Store):
                top.add(x.id)
        if isinstance(n, (ast.FunctionDef, ast.ClassDef)) or n.__class__.__name__ == 'AsyncFunctionDef':
            top.add(n.name)
    inner = (ast.FunctionDef, ast.Lambda, ast.ClassDef, ast.ListComp,
             ast.SetComp, ast.DictComp, ast.GeneratorExp)
    for fn in ast.walk(tree):
        if not (isinstance(fn, ast.FunctionDef) or fn.__class__.__name__ == 'AsyncFunctionDef'):
            continue
        params = set(a.arg for a in fn.args.args + fn.args.kwonlyargs
                     + getattr(fn.args, 'posonlyargs', []))
        for extra in (fn.args.vararg, fn.args.kwarg):
            if extra is not None:
                params.add(extra.arg)
        bound, used, free = {}, {}, set()
        todo = list(fn.body)
        while todo:
            x = todo.pop()
            if isinstance(x, (ast.Global, ast.Nonlocal)):
                free.update(x.names)
            if isinstance(x, ast.alias):
                bound.setdefault((x.asname or x.name).split('.')[0], []).append(at)
            if isinstance(x, (ast.Import, ast.ImportFrom)):
                at = x.lineno
            if isinstance(x, ast.Name):
                (bound if isinstance(x.ctx, ast.Store) else used).setdefault(
                    x.id, []).append(x.lineno)
            if isinstance(x, inner) or x.__class__.__name__ == 'AsyncFunctionDef':
                if hasattr(x, 'name'):
                    bound.setdefault(x.name, []).append(x.lineno)
                continue                 # another scope: its uses run later
            todo.extend(reversed(list(ast.iter_child_nodes(x))))
        for name in sorted(bound):
            if name in params or name in free or name not in top or name not in used:
                continue
            if min(used[name]) < min(bound[name]):
                print('COMPILE\t%s\t%s\t%s' % (f, min(used[name]),
                      "`%s` is used here, but line %s of the same function "
                      "binds `%s` (an import or an assignment), which makes it "
                      "a local name of the whole function: this use fails "
                      "with UnboundLocalError when it runs. Move that import "
                      "or assignment to the top of the module, or use another "
                      "name." % (name, min(bound[name]), name)))
    # a name that is used and exists nowhere (a misspelled name): found by
    # pyflakes, when the image has it. Its other remarks are not errors.
    try:
        from pyflakes import checker, messages
    except Exception:
        continue
    for m in checker.Checker(tree, f).messages:
        if isinstance(m, messages.UndefinedName):
            print('COMPILE\t%s\t%s\t%s' % (f, m.lineno, m.message % m.message_args))
"""

CHECK_JS = r"""
const fs = require('fs'), cp = require('child_process');
let ts = null;
try { ts = require(require.resolve('typescript', {paths: [process.cwd()]})); } catch (e) {}
for (const f of fs.readFileSync('/tmp/rpcheck/files.txt', 'utf8').split('\n')) {
  if (!/\.(js|jsx|mjs|cjs|ts|tsx)$/.test(f) || !fs.existsSync(f)) continue;
  if (!ts) {
    if (/\.(js|mjs|cjs)$/.test(f)) {
      const r = cp.spawnSync(process.execPath, ['--check', f], {encoding: 'utf8'});
      if (r.status !== 0) {
        const lines = (r.stderr || '').trim().split('\n');
        const msg = lines.find(l => /Error/.test(l)) || lines[lines.length - 1] || 'does not parse';
        const m = /:(\d+)\s*$/.exec(lines[0] || '');
        console.log(['COMPILE', f, m ? m[1] : 0, msg.trim()].join('\t'));
      }
    } else {
      console.log(['NOCHECK', f, 0, 'the repository has no TypeScript installed'].join('\t'));
    }
    continue;
  }
  const r = ts.transpileModule(fs.readFileSync(f, 'utf8'), {
    reportDiagnostics: true, fileName: f,
    compilerOptions: {jsx: 'preserve', allowJs: true, target: 'esnext'}});
  for (const d of r.diagnostics || []) {
    const at = d.file ? d.file.getLineAndCharacterOfPosition(d.start).line + 1 : 0;
    console.log(['COMPILE', f, at, ts.flattenDiagnosticMessageText(d.messageText, ' ')].join('\t'));
  }
}
"""


def read_compile(text):
    """{(file, message): line} from the lines the two checks print."""
    found = {}
    for l in text.splitlines():
        bits = l.split("\t")
        if len(bits) == 4 and bits[0] == "COMPILE":
            found[(bits[1], bits[3])] = bits[2]
    return found


def compile_errors(args, task, files, patch_file, log_file, limit=None):
    """What no longer parses because of the patch, as "file:line: message".
    One container: the check on the clean code, the patch, the check again."""
    files = [f for f in files if f.endswith(CODE + (".mjs", ".cjs"))]
    if not files:
        return []
    place = getattr(args, "place", None)
    if place:
        # the user's own repository: the same two checks, run on this machine
        return place.compile_errors(files, log_file, CHECK_PY, CHECK_JS,
                                    read_compile)
    tmp = tempfile.mkdtemp(prefix="rpcheck-")
    run.write(os.path.join(tmp, "files.txt"), "\n".join(files))
    run.write(os.path.join(tmp, "check.py"), CHECK_PY)
    run.write(os.path.join(tmp, "check.js"), CHECK_JS)
    both = ("{ python3 /tmp/rpcheck/check.py; "
            "command -v node >/dev/null 2>&1 && node /tmp/rpcheck/check.js; }; ")
    cmd = ("cd /app 2>/dev/null || cd /testbed; echo @@BEFORE; " + both
           + "{ git apply /tmp/replay.patch || git apply --3way /tmp/replay.patch"
             " || patch --fuzz=3 -p1 -i /tmp/replay.patch; } >/dev/null 2>&1; "
           + "echo @@AFTER; " + both)
    name = "sbp-" + uuid.uuid4().hex[:12]
    try:
        r = run.sh(["docker", "run", "--rm", "--name", name, "--platform",
                    "linux/amd64", "--entrypoint", "bash"]
                   + (["--network", "none"] if args.discovered else [])
                   + ["-v", f"{os.path.realpath(tmp)}:/tmp/rpcheck:ro",
                    "-v", f"{os.path.realpath(patch_file)}:/tmp/replay.patch:ro",
                    run.IMAGE + task, "-c", cmd],
                   timeout=min(1800, max(1, limit) if limit is not None else 1800))
        out = r.stdout
        run.write(log_file, r.stdout + "\n--- stderr ---\n" + r.stderr)
    except subprocess.TimeoutExpired:
        run.sh(["docker", "kill", name])
        out = ""
        run.write(log_file, "TIMEOUT")
    shutil.rmtree(tmp, ignore_errors=True)
    before, _, after = out.partition("@@AFTER")
    was, now = read_compile(before), read_compile(after)
    return sorted(f"{f}:{line}: {msg}" for (f, msg), line in now.items()
                  if (f, msg) not in was)


TURN = """{task}

## Code from the repository

{evidence}

{extra}## Your changes so far

You already edited the repository for this task. The code above is the \
original. The repository now differs from it by this diff, and where the \
diff changed a file, the file reads as in the diff:

{diff}

## What a check of these changes found

{found}
{notes}
Do not edit test files. The SEARCH text of a block must match the file as \
it is now. If nothing needs fixing, write no edit blocks.

To delete a file, write one line outside any block:
DELETE: path/from/repository/root{ask}"""

REVIEW = """

## A second look

This is a second look at your own work, with the code as it stands now. \
Nothing has to change. If your changes already do everything the task asks \
for, say so in one sentence and write no edit blocks.

If something the task asks for is not done yet, or only in part, finish it \
now.

If you left something out because you were not shown the code for it, do \
not guess that code: name it, as described below."""

ASK = """

If you need to see code that is not shown above, to finish the task or to \
fix a failure, do not guess it. End your answer with one line for each \
thing you need, in one of these forms, with nothing else on the line:
NEED FILE: path/from/repository/root
NEED NAME: exact_name
NEED NAME: exact_name in path/from/repository/root
NEED SEARCH: a few words saying which code you need
FILE gives you that file whole, as it is now. NAME gives you the whole \
definition of the function, class or method with exactly that name. Use \
SEARCH only when you know neither the file nor the name. You will get one \
more turn with that code. Ask only for what you will use."""

EXTRA = """## More code from the repository

{code}

"""

MISSED = """### {path} (the whole file, as it is now)
An edit block of your previous turn named this file and could not be \
applied to it. Copy the SEARCH text of a new block from these lines.
```
{text}
```"""


def missed_files(repo, problems, skip=()):
    """The files that an edit block could not be applied to, each whole and
    as it is now: a block fails when its SEARCH text is not in the file, and
    the writer can only copy that text from the file itself."""
    parts = []
    for path in dict.fromkeys(x.get("file") for x in problems
                              if isinstance(x, dict) and x.get("file")):
        full = os.path.join(repo, path)
        if path not in skip and os.path.isfile(full):
            parts.append(MISSED.format(path=path, text=run.read(full)))
    return "\n\n".join(parts)

COMPILE_PART = """These files parsed in the original code and do not parse \
now (file:line: message). Write the edit blocks that fix them:
{errors}"""

APPLY_PART = """These edit blocks of your previous turn could not be \
applied, so their change is not in the diff above:
{problems}"""

TESTS_PART = """Tests that were already in the repository and touch the \
files you changed were run on the original code and on the code as it is \
now. These tests passed on the original code and do not pass now:
{broke}

What the test run printed about them:

{details}

For each of them: if the test checks behaviour that the task asks you to \
change or remove, it is expected to fail. Say so in one sentence and \
change nothing for it. Otherwise your edits broke something that must keep \
working: write the edit blocks that fix your code."""

NOTES_PART = """
## What you said in your previous turn

{notes}
"""


def prose(answer):
    """A writer's answer without its edit blocks: what it said in words."""
    return re.sub(r"\n{3,}", "\n\n", run.PIECE.sub("", answer)).strip()


DELETE = re.compile(r"^[ \t]*DELETE:[ \t]*`?([^\n`]+?)`?[ \t]*$", re.M)


def delete_files(repo, answer, touched, created):
    """Removes the files the answer names on DELETE lines. Returns
    (deleted, problems), the problems in the form apply_edits gives."""
    root = os.path.realpath(repo)
    deleted, problems = [], []
    for path in dict.fromkeys(DELETE.findall(answer)):
        full = os.path.realpath(os.path.join(root, path))
        if not full.startswith(root + os.sep):
            problems.append({"file": path, "error":
                             "DELETE: the path is outside the repository."})
        elif is_test_code(path):
            problems.append({"file": path, "error":
                             "DELETE: this is a test file. It was not deleted."})
        elif not os.path.isfile(full):
            problems.append({"file": path, "error":
                             "DELETE: this file does not exist."})
        else:
            os.remove(full)
            created.discard(path)
            touched.add(path)
            deleted.append(path)
    return deleted, problems


NEED = re.compile(r"^\s*NEED(?:[ \t]+(FILE|NAME|SEARCH))?:\s*(.+?)\s*$", re.M)
ENGINE = threading.Lock()     # the engine reads one repository at a time


def read_needs(answer):
    """What the writer asked to see, each once: "FILE: path", "NAME: name",
    "NAME: name in path", "SEARCH: words". A NEED line without a form is
    kept as written."""
    needs = []
    for kind, text in NEED.findall(answer):
        text = text.strip("`'\" ")
        if text:
            needs.append(f"{kind}: {text}" if kind else text)
    return list(dict.fromkeys(needs))


def repo_files(repo):
    return [p for p in run.sh(["git", "-C", repo, "ls-files"]).stdout.split("\n") if p]


def real_file(repo, word, files):
    """The path in the repository that `word` names: the path itself, or
    the one file whose path ends with it. None when there is none, or more
    than one."""
    word = word.strip("`'\"()[]<>,;: ").lstrip("./")
    if not word or word.endswith("/"):
        return None
    if os.path.isfile(os.path.join(repo, word)):
        return word
    ends = [p for p in files if p.endswith("/" + word)]
    return ends[0] if len(ends) == 1 else None


def fetch_needs(args, repo, needs, say):
    """The code the writer asked for, as it is in the repository now, and
    nothing around it.
    FILE: path           the whole file, read from disk.
    NAME: name [in path] every definition with exactly that name, read by the
                         service with no judge call (POST /api/read_asked);
                         with a path, the definition in that file. When the
                         name is not found: the whole file if a path was
                         given, otherwise a search for the name.
    SEARCH: words        a question to the evidence engine, which gathers the
                         code for it as it did for the task in turn 1.
    A NEED line in none of these forms: every file it names, whole; when it
    names no file, a search with its words."""
    parts, record = [], []
    files = repo_files(repo)

    def whole(path, need, why=""):
        text = run.read(os.path.join(repo, path))
        parts.append(f"### {path} (the whole file, as it is now)\n```\n{text}\n```")
        record.append({"need": need, "how": "file", "file": path,
                       "chars": len(text)})
        say(f"    asked: {need} → {path}, the whole file{why} "
            f"({len(text):,} characters)")

    def by_name(name, path):
        """The definitions of `name` (in `path` when given), or []."""
        tries = [name] + ([name.split(".")[-1]] if "." in name else [])
        with ENGINE:
            run.wait_for_service(args.url)
            run.post(f"{args.url}/api/qa/repo?folder={urllib.parse.quote(repo)}")
            for sym in tries:
                try:
                    found = run.post(f"{args.url}/api/read_asked", {"need": [
                        {"symbol": sym, "file": path or ""}]}).get("found") or []
                except Exception as e:
                    say(f"    (reading `{sym}` by name failed: {e})")
                    return []
                if path:
                    found = [f for f in found if f["file"] == path
                             or f["file"].endswith("/" + path)]
                if found:
                    return found
        return []

    def search(words, need):
        with ENGINE:
            run.wait_for_service(args.url)
            run.post(f"{args.url}/api/qa/repo?folder={urllib.parse.quote(repo)}")
            res = run.gather(args.url, repo, words)
        text, _ = run.evidence_text(repo, res)
        pieces = len(res.get("evidence") or [])
        info = res.get("info") or {}
        cost = sum((info.get(k) or {}).get("cost") or 0 for k in ("select", "expand"))
        parts.append(f"### You asked for: {words}\n\n"
                     + (text if pieces else "(the search found no code for this)"))
        record.append({"need": need, "how": "engine", "pieces": pieces,
                       "chars": len(text), "secs": res.get("secs"), "cost": cost})
        say(f"    asked: {need} → {pieces} piece(s) from a search "
            f"({len(text):,} characters, {res.get('secs')}s)")

    for need in needs:
        kind, _, text = need.partition(": ")
        if kind == "FILE":
            path = real_file(repo, text.split()[0] if text.split() else "", files)
            if path:
                whole(path, need)
            else:
                word = (text.split() or [""])[0].strip("`'\"()[]<>,;: ").lstrip("./")
                same = [p for p in files if word and p.endswith("/" + word)]
                parts.append(f"### {text}\n" + (
                    "(several files of the repository end with this path:\n"
                    + "\n".join("- " + p for p in same) + ")" if same else
                    "(there is no such file in the repository)"))
                record.append({"need": need, "how": "no such file",
                               "same_name": len(same)})
                say(f"    asked: {need} → no such file"
                    + (f" ({len(same)} files end with this path)" if same else ""))
        elif kind == "NAME":
            m = re.match(r"^(.+?)\s+in\s+(\S+)\s*$", text)
            name = (m.group(1) if m else text).strip("`'\" ").rstrip("()")
            path = real_file(repo, m.group(2), files) if m else None
            found = by_name(name, path)
            if found:
                parts.append(f"### You asked for: {text}\n\n" + "\n\n".join(
                    f"#### {f['file']} — {f['symbol']} (line {f['line']})\n"
                    f"```\n{f['code']}\n```" for f in found))
                chars = sum(len(f["code"]) for f in found)
                record.append({"need": need, "how": "by name",
                               "pieces": len(found), "chars": chars})
                say(f"    asked: {need} → {len(found)} definition(s), read by "
                    f"name ({chars:,} characters)")
            elif path:
                whole(path, need, f" (no definition named `{name}` was found in it)")
            else:
                search(name if not m else text, need)
        elif kind == "SEARCH":
            search(text, need)
        else:
            named = list(dict.fromkeys(
                p for p in (real_file(repo, w, files) for w in need.split()) if p))
            for path in named:
                whole(path, need)
            if not named:
                search(need, need)
    return "\n\n".join(parts), record


def turn_message(task_text, evidence, diff, broke, details, errors, problems,
                 notes, extra="", can_ask=False, review=False, note="",
                 own=""):
    found = []
    if errors:
        found.append(COMPILE_PART.format(errors="\n".join("- " + e for e in errors)))
    if problems:
        found.append(APPLY_PART.format(problems="\n".join(
            f"- {x.get('file')}: {x.get('error')} The SEARCH text began: "
            f"{(x.get('search') or '').strip().splitlines()[0] if (x.get('search') or '').strip() else ''}"
            if isinstance(x, dict) else "- " + str(x) for x in problems)))
    if broke:
        found.append(TESTS_PART.format(broke="\n".join("- " + n for n in broke),
                                       details=details))
    if not found and extra:
        found.append("The checks found nothing new. You asked for more code "
                     "to finish the task: it is above.")
    elif not found:
        # said as it is: what was checked, and what could not be
        found.append("Every file you changed still parses. " + (
            "No test that is already in the repository touches the files "
            "you changed, so no test was run." if "no test" in note else
            "The tests of the repository that touch those files were run, "
            "but their output could not be read." if "could not be read" in note
            else "The tests that were already in the repository and touch "
                 "those files still pass."))
    if own:
        found.append(own)
    return TURN.format(task=task_text, evidence=evidence, diff=diff,
                       extra=EXTRA.format(code=extra) if extra else "",
                       found="\n\n".join(found),
                       notes=NOTES_PART.format(notes=notes) if notes else "",
                       ask=(REVIEW if review else "") + (ASK if can_ask else ""))


OWN_ASK = """

## Your changes

You already edited the repository for this task. The code above is the \
original. The repository now differs from it by this diff:

{diff}

{tests}## Now write a test of your own

For this one answer the rule "Do not write or change tests" does not apply. \
Write one new test file that checks what the task asks for. It will be run \
now, with the repository's own test runner, on the code as it is with your \
changes.

- Put the file where the repository keeps its tests and name it the way \
they are named, so the runner finds it. Follow the tests shown above: the \
same imports, fixtures and helpers. Use nothing that is not in the repository.
- Build the test on the fixtures and helpers of the repository that you \
were shown. Do not make a stand-in of your own for an object that the \
repository's fixtures give you: a stand-in behaves the way you expect, and \
the real object may not.
- Take every expected result from the text of the task, not from your diff. \
The diff only tells you where things are and what they are called.
- Check each thing the task demands, and each example the task gives.
- Keep it small and quick: no network, no waiting.

You have no tools here: you cannot run commands, list folders or open \
files, and a request to do so is not carried out. Everything you can see \
of the repository is above. Write the test from that, in this answer.

Answer with one edit block that makes the file: its FILE line, an empty \
SEARCH part, and the whole file as the new text. Change no other file."""

OWN_TESTS = """## Tests and fixtures of the repository

These pieces of the repository's own tests, fixtures and test helpers were \
gathered for what you changed. They show how this repository builds the \
objects its tests work on.

{code}

"""

OWN_PART = """The test you wrote for this task ({path}) was run on the code \
as it is now. {passed} of its checks passed. These did not:
{failed}

What the test run printed about them:

{details}

The test can be wrong as well as the code. For each of them decide which \
it is. If the code is wrong, write the edit blocks that fix the code. If \
the test is wrong, say so in one sentence and change nothing for it. Do not \
edit the test file."""

OWN_NOTHING = """The test you wrote for this task ({path}) was run on the \
code as it is now, and the run gave no result for it: the runner did not \
find the file, or could not load it. Nothing can be said from it."""

OWN_BROKEN = """The test you wrote for this task ({path}) could not be \
loaded, so it checked nothing. What the test run printed:

{details}

Write the test file again so that it loads: one edit block with the FILE \
line {path}, an empty SEARCH part, and the whole new file as the new text. \
Import only names that you can see in the code shown to you, from the files \
where they are defined. It will be run after this turn. This is the one \
case in which you write to the test file."""

OWN_FINE = """The test you wrote for this task ({path}) was run on the code \
as it is now: all {passed} of its checks pass."""

# with --discovered the run is not counted test by test: the same two texts,
# without the number of checks that passed
OWN_FINE_PLAIN = """The test you wrote for this task ({path}) was run on the \
code as it is now: it passes."""

OWN_PART_PLAIN = """The test you wrote for this task ({path}) was run on the \
code as it is now. These of its checks did not pass:
{failed}

What the test run printed about them:

{details}

The test can be wrong as well as the code. For each of them decide which \
it is. If the code is wrong, write the edit blocks that fix the code. If \
the test is wrong, say so in one sentence and change nothing for it. Do not \
edit the test file."""


def marks_cache(args):
    """True when the writer's provider wants the cached part marked in the
    request (Anthropic's models). Other providers, DeepSeek among them, keep
    the start of a request by themselves and take no mark."""
    return args.model.startswith("anthropic/")


def first_calls(args):
    """The settings for turn 1 and for the own-test call: the same as for
    the other turns, with --first-reasoning in place of --reasoning when it
    is given."""
    if args.first_reasoning is None:
        return args
    return argparse.Namespace(**{**vars(args), "reasoning": args.first_reasoning})


def writer_call(args, messages, base, clock=None):
    """run.writer_answer, and patience when the provider refuses the call
    for lack of credit (402): the call is sent again after the wait the
    provider names, until it goes through. The run then waits for credit
    where it would otherwise stop one task after the other. The waiting is
    not the agent's time: the task's clock stands still meanwhile."""
    while True:
        try:
            answer, use = run.writer_answer(args.key, args, messages, base)
            lost = use.get("thinking_call_without_answer")
            if lost:
                # the thinking call that gave no answer was paid for as well
                use["cost_of_answer_call"] = use.get("cost")
                use["cost"] = (use.get("cost") or 0) + (lost.get("cost") or 0)
                print(f"  that thinking call cost ${lost.get('cost') or 0:.4f}; "
                      "it is counted in this call's cost", flush=True)
            return answer, use
        except RuntimeError as e:
            if "(402)" not in str(e):
                raise
            m = re.search(r'"Retry-After"\s*:\s*"?(\d+)', str(e))
            wait = int(m.group(1)) if m else 120
            print(f"  [{time.strftime('%H:%M:%S')}] OpenRouter refused a call "
                  f"for lack of credit (402). Waiting {wait}s and sending it "
                  "again. Add credit if this goes on.", flush=True)
            time.sleep(wait)
            if clock is not None:
                clock["paused"] += wait


NEW_NAME = re.compile(
    r"^\+\s*(?:async\s+)?(?:def|class|function)\s+([A-Za-z_]\w*)"
    r"|^\+\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_]\w*)\s*=\s*(?:async\s*)?(?:function|\()"
    r"|^\+\s*(?:[\w.]+\.)?([A-Za-z_]\w*)\s*=\s*(?:async\s+)?function", re.M)


def test_evidence(args, home, repo, diff, touched, first_res, say):
    """A second question to the evidence engine, for the own-test call: the
    repository's existing tests, fixtures and test helpers for what turn 1
    changed. The engine picks the pieces, as it does for turn 1. Pieces the
    writer already has from the first evidence are left out. Returns
    (text for the writer, record)."""
    names = list(dict.fromkeys(n for m in NEW_NAME.findall(diff) for n in m if n))
    files = sorted(touched)
    question = ("Which existing tests, test fixtures and test helpers of this "
                "repository cover, or would be used to test, "
                + (", ".join(names) + " in " if names else "the code in ")
                + ", ".join(files) + "? Show the fixtures that build the "
                "objects this code works on.")
    with ENGINE:
        res = run.gather(args.url, repo, question)
    run.write(os.path.join(home, "own_test_evidence.json"), json.dumps(res, indent=1))
    have = {(e.get("file"), (e.get("code") or "").strip())
            for e in (first_res.get("evidence") or [])}
    kept = [e for e in (res.get("evidence") or [])
            if (e.get("code") or "").strip()
            and (e.get("file"), (e.get("code") or "").strip()) not in have]
    info = res.get("info") or {}
    record = {"question": question, "gathered": len(res.get("evidence") or []),
              "kept": len(kept), "secs": res.get("secs"),
              "from_tests": sum(1 for e in kept if is_test_code(e.get("file") or "")),
              "cost": sum((info.get(k) or {}).get("cost") or 0
                          for k in ("select", "expand"))}
    text, _ = run.evidence_text(repo, {"evidence": kept})
    record["chars"] = len(text)
    say(f"  own test: {record['gathered']} piece(s) gathered for it, "
        f"{record['kept']} new to the writer ({record['from_tests']} from test "
        f"code), {len(text):,} characters ({record['secs']}s)")
    return (text if kept else ""), record


def write_own_test(args, home, repo, task_text, ev_text, diff, warm, say,
                   clock=None, tests="", where=""):
    """One writer call after turn 1: a new test file for what the task asks.
    Returns (path, text of the file, its diff, the call's record); the path
    is None when the answer made no new test file. The file is written into
    the copy of the repository; it is never part of the patch."""
    shared = shared_text(task_text, ev_text)
    first_block = {"type": "text", "text": shared}
    if warm and marks_cache(args):
        first_block["cache_control"] = {"type": "ephemeral"}
    message = OWN_ASK.format(
        diff=diff, tests=OWN_TESTS.format(code=tests) if tests else "") + where
    if getattr(args, "place", None):
        assert OWN_RULE in message
        message = message.replace(OWN_RULE, OWN_RULE_HERE)
    answer, use = writer_call(
        first_calls(args),
        [{"role": "system", "content": system_text(args)},
         {"role": "user", "content": [first_block,
                                      {"type": "text", "text": message}]}],
        os.path.join(home, "own_test"), clock)
    run.write(os.path.join(home, "own_test_message.txt"), shared + message)
    run.write(os.path.join(home, "own_test_answer.txt"), answer)
    say(f"  own test: the writer read {use.get('input') or 0:,} tokens "
        f"({use.get('cached_tokens') or 0:,} from the cache, "
        f"{use.get('cache_write_tokens') or 0:,} written to it), "
        f"cost ${use.get('cost') or 0:.4f}")
    root = os.path.realpath(repo)
    for path, search, new, _ in run.read_blocks(answer):
        full = os.path.realpath(os.path.join(root, path or ""))
        if (path and new is not None and not (search or "").strip()
                and full.startswith(root + os.sep) and not os.path.exists(full)
                and path.endswith(CODE)):
            text = new if new.endswith("\n") else new + "\n"
            run.write(full, text)
            own_diff = own_diff_of(args, repo, path)
            say(f"  own test: {path} ({len(text):,} characters)")
            return path, text, own_diff, use
    say("  own test: the answer made no new test file")
    return None, "", "", use


# ── where the code is ────────────────────────────────────────────────────────
# A benchmark task: a copy of the repository on this machine, and the task's
# container for everything that runs. The user's own repository: args.place
# (rp_agent/frame/local.py), with everything on this machine. The frame is
# the same; these few functions are where the two differ.

NO_TESTS = "- Change source code only. Do not write or change tests."
TESTS_WHEN_ASKED = "- Write or change tests only when the task asks for tests."
OWN_RULE = ('For this one answer the rule "Do not write or change tests" does '
            "not apply. ")
OWN_RULE_HERE = ("For this one answer, write a test whether or not the task "
                 "asks for one. ")


def system_text(args):
    """The writer's standing instructions. In a benchmark task the writer
    never writes tests: the benchmark's hidden tests judge the change. In
    the user's own repository the request may ask for tests, and then the
    writer writes them: that one rule is the other way round."""
    if getattr(args, "place", None):
        assert NO_TESTS in run.SYSTEM
        return run.SYSTEM.replace(NO_TESTS, TESTS_WHEN_ASKED)
    return run.SYSTEM


ADDED_PART = """Your changes add test files ({paths}). They were run on the \
code as it is now. These tests fail:
{failed}

What the test run printed about them:

{details}

A failing test shows a fault in the code or in the test. Repair the one \
that is wrong."""


def own_diff_of(args, repo, path):
    """The own test as a diff, to replay it in a container. In the user's
    own repository the file is in the working folder itself, so there is
    nothing to replay; the place only notes that the frame made the file."""
    place = getattr(args, "place", None)
    if place:
        place.remember([path], new=True)
        return ""
    run.sh(["git", "-C", repo, "add", "-N", "--", path])
    return run.sh(["git", "-C", repo, "-c", "core.fileMode=false",
                   "diff", "HEAD", "--", path]).stdout


def patch_of(args, repo, touched, created):
    """The changes so far, as a patch."""
    place = getattr(args, "place", None)
    if place:
        return place.patch(touched, created)
    return run.make_patch(repo, touched, created)


def before_writing(args, answer):
    """Called before a writer's answer is applied. In the user's own
    repository the place keeps each file as it was before the frame first
    wrote to it: that is what the changes are compared with."""
    place = getattr(args, "place", None)
    if place:
        place.remember([b[0] for b in run.read_blocks(answer) if b[0]]
                       + DELETE.findall(answer))


def command_limit(args, task):
    """The seconds one test command may run."""
    place = getattr(args, "place", None)
    return place.limit if place else run.verifier_timeout(args.bench, task)


def agent_budget(bench, task):
    """The seconds the benchmark gives the agent for a task: [agent]
    timeout_sec of its task.toml (50 minutes in every task of V2)."""
    toml = run.read(os.path.join(bench, "v2", "tasks", task, "task.toml"))
    m = re.search(r"\[agent\][^\[]*?timeout_sec\s*=\s*([0-9.]+)", toml, re.S)
    return float(m.group(1)) if m else 3000.0


def task_cost(o):
    """Everything one task cost, from its record: the evidence, every
    writer call, the test model's calls and the code fetched on request."""
    return (((o.get("turn1") or {}).get("cost") or 0)
            + (((o.get("own_test") or {}).get("writer") or {}).get("cost") or 0)
            + (((o.get("own_test") or {}).get("evidence") or {}).get("cost") or 0)
            + ((o.get("discovery") or {}).get("cost") or 0)
            + (((o.get("discovery") or {}).get("clean_end") or {}).get("cost") or 0)
            + sum(((c.get("writer") or {}).get("cost") or 0)
                  + ((c.get("reader") or {}).get("cost") or 0)
                  + sum((x.get("cost") or 0) for x in (c.get("fetched") or []))
                  for c in (o.get("turns") or [])))


def minutes(secs):
    return f"{int(secs) // 60}m {int(secs) % 60:02d}s"


def shared_text(task_text, evidence):
    """What every turn of a task begins with, word for word: it is the whole
    message of turn 1 (as swebench_pro_run sends it) and the start of the
    message of turns 2 and 3."""
    return f"{task_text}\n\n## Code from the repository\n\n{evidence}"


def first_turn(args, task, home, repo, task_text, say, clock=None):
    """Evidence and turn 1 of a task, as swebench_pro_run does them: the
    same question to the engine, the same message to the writer. The one
    difference is in how the message is sent: marked for the provider's
    cache, so turns 2 and 3 read the task and the evidence from it.
    Returns (evidence text, touched, created, apply problems, record)."""
    ev_file = os.path.join(home, "evidence.json")
    if not os.path.exists(ev_file):
        with ENGINE:
            res = run.gather(args.url, repo, run.pr_description(task_text))
        run.write(ev_file, json.dumps(res, indent=1))
    res = run.load(ev_file)
    ev_text, _ = run.evidence_text(repo, res)
    info = res.get("info") or {}
    # The index of the repository, as the engine reported it: the seconds of
    # the SQLite index (the files cut) and of Semble's index, inside the
    # evidence's seconds. With one position per index, this is what a
    # repository costs each time it takes the position over.
    sem = info.get("semble") or {}
    index = {"cut_secs": sem.get("cut_secs"), "cut_files": sem.get("cut_files"),
             "semble_secs": sem.get("index_secs"),
             "semble_how": sem.get("index_how")}
    record = {"evidence": {
        "secs": res.get("secs"), "pieces": len(res.get("evidence") or []),
        "cost": sum((info.get(k) or {}).get("cost") or 0
                    for k in ("select", "expand")),
        "index": index}}
    say(f"  evidence: {record['evidence']['pieces']} piece(s) "
        f"({record['evidence']['secs']}s)")
    if index["cut_secs"] is not None and index["semble_secs"] is not None:
        say(f"  index, inside that time: {index['cut_secs']}s to cut "
            f"{index['cut_files']} file(s) + {index['semble_secs']}s Semble "
            f"({index['semble_how']})")
    answer_file = os.path.join(home, "turn1_answer.txt")
    use_file = os.path.join(home, "turn1_use.json")
    if os.path.exists(answer_file) and os.path.exists(use_file):
        answer, use = run.read(answer_file), run.load(use_file)
        say("  turn 1: the answer saved by an earlier start of this run is used")
    else:
        record["cache_at"] = time.time()
        block = {"type": "text", "text": shared_text(task_text, ev_text)}
        if marks_cache(args):
            block["cache_control"] = {"type": "ephemeral"}
        answer, use = writer_call(
            first_calls(args),
            [{"role": "system", "content": system_text(args)},
             {"role": "user", "content": [block]}],
            os.path.join(home, "turn1"), clock)
        run.write(answer_file, answer)
        run.write(use_file, json.dumps(use, indent=1))
        say(f"  turn 1: the writer read {use.get('input') or 0:,} tokens "
            f"({use.get('cached_tokens') or 0:,} from the cache, "
            f"{use.get('cache_write_tokens') or 0:,} written to it), "
            f"cost ${use.get('cost') or 0:.4f}")
    touched, created = set(), set()
    before_writing(args, answer)
    applied, problems = run.apply_edits(repo, answer, touched, created)
    record.update({"writer": use, "applied": applied,
                   "apply_problems": [str(x) for x in problems]})
    say(f"  turn 1: {applied} edit(s) applied, {len(problems)} could not be applied")
    return ev_text, touched, created, problems, record


def verdict(state):
    turn = state.get("turn2") or state.get("turn1") or {}
    return (turn.get("judge") or {}).get("result") or "not judged"


def work(args, task, home, repo, task_text, budget, clock, ev_text, touched,
         created, problems, out, first_res, say):
    """What follows turn 1, wherever the code is (a benchmark task, or the
    user's own repository): test discovery, the own test, the checks after
    each turn, turns 2 and 3. `out` is the record of the task and is filled
    in here. Returns (the patch of turn 1, its file, the patch at the end,
    its file)."""
    spent = lambda: time.time() - clock["start"] - clock["paused"]
    left = lambda: budget - spent()
    first = patch_of(args, repo, touched, created)
    cur_file = os.path.join(home, "after_turn1.patch")
    run.write(cur_file, first)
    first_file = cur_file
    # The provider keeps the cached task and evidence for five minutes after
    # they were last sent. A turn marks them for the cache only while that
    # holds: then it reads them at a tenth of the price. After five minutes
    # the mark would only buy a new copy at 1.25 times the price, for a next
    # turn that the same slow checks would make late again.
    cache_at = (out.get("turn1") or {}).get("cache_at")
    cur, notes, clean_runs = first, "", {}
    extra, asked = "", []
    out["turns"] = []
    out["out_of_time"] = ""
    # --discovered: the test commands for this repository. They are found by
    # the cheap model when none is saved yet, and checked on this task's
    # code (discovered_tests.py). This comes before the own test, which is
    # told where a new test file goes.
    runners = []
    one_turn = getattr(args, "one_turn", False)
    out["one_turn"] = one_turn
    if one_turn:
        say("  no tests (one turn): the change of turn 1 is the result")
    if args.discovered and not one_turn and first.strip() and left() > 0:
        def ask_engine(question):
            with ENGINE:
                return run.gather(args.url, repo, question)
        runners, out["discovery"] = discovered_tests.runners_for_task(
            args, task, home, repo, ask_engine, clock, left,
            command_limit(args, task), say, is_test_code)
        if runners and left() > 0:
            # before the commands are used: do they end with 0 on the test
            # files of this task, when no test fails in them?
            runners, ended = discovered_tests.clean_end(
                args, task, home, repo, runners, out["discovery"],
                [] if args.whole else affected_tests(repo, sorted(touched)),
                clean_runs, ask_engine, clock, left,
                command_limit(args, task), say, is_test_code)
            if ended:
                out["discovery"]["clean_end"] = ended
    own_path, own_text, own_diff = None, "", ""
    if args.own_test and not one_turn and first.strip() and left() > 0:
        tests_text, tests_record = "", None
        if args.test_evidence:
            tests_text, tests_record = test_evidence(
                args, home, repo, first, touched, first_res, say)
        warm = cache_at is not None and time.time() - cache_at < 300
        cache_at = time.time() if warm else None
        own_path, own_text, own_diff, use = write_own_test(
            args, home, repo, task_text, ev_text, first, warm, say, clock,
            tests=tests_text,
            where=discovered_tests.new_test_rules(runners))
        out["own_test"] = {"path": own_path, "writer": use}
        if tests_record:
            out["own_test"]["evidence"] = tests_record

    def time_up(where):
        out["out_of_time"] = where
        say(f"  the {minutes(budget)} of the task ran out ({where}): the "
            "patch as it stands goes to the judge")

    for turn in (() if one_turn else (2, 3)):
        if left() <= 0:
            time_up(f"before the checks of turn {turn}")
            break
        # the two checks, on the code as it is now, against the original
        tests = [] if args.whole else [
            t for t in affected_tests(repo, sorted(touched)) if t != own_path]
        own_now = [own_path] if own_path else []
        broke, after_out, note = [], "", ""
        idle = []          # test files not run again: nothing passed in them
        own_failed, own_passed, own_seen = [], 0, False
        before, after = {}, {}
        found = None       # the checks through test discovery (--discovered)
        # the test files the change itself adds (the user's own repository,
        # when the request asks for tests): they are run on the changed code
        added = sorted(p for p in created
                       if is_test_code(p) and p != own_path) \
            if getattr(args, "place", None) else []
        if args.discovered:
            found = discovered_tests.check(
                args, task, runners, tests, own_path, cur + own_diff,
                clean_runs, home, turn, left,
                command_limit(args, task), say, added=added)
            if found["timeout"]:
                time_up(f"during the test run after turn {turn - 1}")
                break
            broke, note = found["broke"], found["note"]
            own_failed, own_seen = found["own_failed"], found["own_seen"]
        elif not tests and not own_now and not args.whole:
            note = "no test of the repository touches the changed files"
        else:
            # the patch for this check: the changes, and the own test with them
            check_file = cur_file
            if own_now:
                check_file = os.path.join(home, f"check_after_turn{turn - 1}.patch")
                run.write(check_file, cur + own_diff)
            before_out, s1 = "", 0
            if tests or args.whole:
                key = tuple(tests)
                if key not in clean_runs:
                    clean_runs[key] = run_tests(
                        args, task, tests, None,
                        os.path.join(home, f"tests_original_{len(clean_runs) + 1}.log"),
                        limit=left())
                before_out, s1 = clean_runs[key]
            # a test file in which nothing passed on the original code is
            # not run again: none of its tests can be broken by the change
            again = tests
            if tests and before_out != "TIMEOUT":
                again, idle = worth_running_again(tests, read_results(before_out))
            if before_out == "TIMEOUT":
                after_out, s2 = "TIMEOUT", 0
            elif idle and not again and not own_now:
                after_out, s2 = "", 0       # no test is left to run again
            else:
                after_out, s2 = run_tests(
                    args, task, again + own_now, check_file,
                    os.path.join(home, f"tests_after_turn{turn - 1}.log"),
                    limit=left())
            if "TIMEOUT" in (before_out, after_out):
                time_up(f"during the test run after turn {turn - 1}")
                break
            before = read_results(before_out)
            after = read_results(after_out, own_path)
            mine = lambda n: own_path is not None and (
                n == own_path or n.startswith(own_path + "::")
                or n.startswith(own_path + " > "))
            own_names = [n for n in after if mine(n)]
            own_seen = bool(own_names)
            own_failed = sorted(n for n in own_names if after[n] == "fail")
            own_passed = sum(1 for n in own_names if after[n] == "pass")
            # the tests of the repository: without the own test's names
            after_old = {n: v for n, v in after.items() if not mine(n)}
            broke = sorted(n for n, v in before.items()
                           if v == "pass" and after_old.get(n) != "pass")
            # a test file is named only when none of its tests is named
            broke = [n for n in broke
                     if not any(o.startswith(n + " > ") or o.startswith(n + "::")
                                for o in broke)]
            if tests or args.whole:
                say(f"  after turn {turn - 1}: tests {len(tests)} file(s) | original: "
                    f"{sum(v == 'pass' for v in before.values())} of {len(before)} "
                    f"passed ({s1}s) | now: {sum(v == 'pass' for v in after_old.values())}"
                    f" of {len(after_old)} passed ({s2}s) | broken: {len(broke)}")
                if idle:
                    say(f"    ({len(idle)} of the {len(tests)} test file(s) "
                        "not run again: none of their tests passed on the "
                        "original code)")
                if not before:
                    note = "the test run could not be read"
                elif not broke:
                    note = "the changes broke none of the tests"
            else:
                note = "no test of the repository touches the changed files"
            if own_now:
                say(f"  after turn {turn - 1}: own test: "
                    + (f"{own_passed} passed, {len(own_failed)} failed"
                       if own_seen else "the run gave no result for it")
                    + (f" ({s2}s)" if not tests else ""))
            after = after_old
        per_file = {}
        for n in ([] if found else broke):
            f = n.split("::")[0].split(" > ")[0]
            per_file[f] = per_file.get(f, 0) + 1
        for f in sorted(per_file):
            say(f"    ✗ {f}: {per_file[f]} test(s)")
        errors = compile_errors(args, task, sorted(touched), cur_file,
                                os.path.join(home, f"compile_after_turn{turn - 1}.log"),
                                limit=left())
        if left() <= 0:
            time_up(f"during the checks after turn {turn - 1}")
            break
        say(f"  after turn {turn - 1}: compile check: {len(errors)} problem(s)")
        for e in errors:
            say(f"    ✗ {e}")
        check = {"after_turn": turn - 1, "tests": tests, "note": note,
                 "tests_not_run_again": idle,
                 "broke": broke, "compile_errors": errors,
                 "apply_problems": [str(x) for x in problems]}
        if found:
            check.update({"reader": found["reader"], "test_runs": found["runs"],
                          "tests_without_command": found["no_runner"],
                          "tests_that_cannot_run": found["cannot_run"]})
        own_said = ""
        # the own test did not load: in turn 2 the writer may write it again
        own_broken = found["own_broken"] if found else (
            bool(own_now) and own_path in own_failed)
        # what the test run printed about the own test's failures
        own_printed = (lambda: found["own_details"]) if found else (
            lambda: failure_text(after_out, own_failed, own_path))
        if own_now:
            check.update({"own_failed": own_failed, "own_passed": own_passed,
                          "own_seen": own_seen, "own_broken": own_broken})
            own_said = (OWN_BROKEN.format(
                            path=own_path,
                            details=own_printed()
                            or "(The test run printed no report for it.)")
                        if own_broken and turn == 2 else
                        OWN_NOTHING.format(path=own_path)
                        if not own_seen or own_broken else
                        (OWN_FINE_PLAIN.format(path=own_path) if found else
                         OWN_FINE.format(path=own_path, passed=own_passed))
                        if not own_failed else
                        (OWN_PART_PLAIN if found else OWN_PART).format(
                            path=own_path, passed=own_passed,
                            failed="\n".join("- " + n for n in own_failed),
                            details=own_printed()
                            or "(The test run printed no separate report "
                               "for them.)"))
        added_failed = (found or {}).get("added_failed") or []
        if added:
            check.update({"added_tests": added, "added_failed": added_failed})
        if added_failed:
            own_said = "\n\n".join(x for x in (own_said, ADDED_PART.format(
                paths=", ".join(added),
                failed="\n".join("- " + n for n in added_failed),
                details=found["added_details"]
                or "(The test run printed no separate report for them.)")) if x)
        out["turns"].append(check)
        second_look = args.review and turn == 2
        if not broke and not errors and not problems and not extra \
                and not second_look and not own_failed and not added_failed:
            say(f"  nothing to repair after turn {turn - 1}"
                + (f" ({note})" if note else ""))
            break
        # turn 2 may ask for code; turn 3 is the last, so it may not
        # a block that did not apply: its file goes with the turn, whole
        missed = missed_files(repo, problems, skip=(own_path,))
        if missed:
            say(f"  (the files of the blocks that did not apply are sent "
                f"whole with turn {turn}: {len(missed):,} characters)")
        message = turn_message(task_text, ev_text, cur, broke,
                               (found["details"] if found else
                                test_details(before, after, after_out, broke,
                                             own_path))
                               if broke else "",
                               errors, problems, notes,
                               "\n\n".join(x for x in (extra, missed) if x),
                               can_ask=(turn == 2), review=second_look,
                               note=note, own=own_said)
        say(f"  writer: turn {turn} ({len(message):,} characters)…")
        # The task and the evidence open every turn of a task, word for word.
        # They are sent as a block of their own, marked for the provider's
        # cache: the next turn reads them at a tenth of the price. The text
        # the writer gets is the same as before.
        shared = shared_text(task_text, ev_text)
        assert message.startswith(shared)
        warm = cache_at is not None and time.time() - cache_at < 300
        first_block = {"type": "text", "text": shared}
        if not marks_cache(args):
            pass          # this provider caches by itself: nothing to mark
        elif warm:
            first_block["cache_control"] = {"type": "ephemeral"}
            cache_at = time.time()
        else:
            cache_at = None
            say("  (more than five minutes since the last call: the cache is "
                "gone, this turn is sent without it)")
        answer, use = writer_call(
            args,
            [{"role": "system", "content": system_text(args)},
             {"role": "user", "content": [
                 first_block,
                 {"type": "text", "text": message[len(shared):]}]}],
            os.path.join(home, f"turn{turn}"), clock)
        say(f"  turn {turn}: the writer read {use.get('input') or 0:,} tokens "
            f"({use.get('cached_tokens') or 0:,} from the cache, "
            f"{use.get('cache_write_tokens') or 0:,} written to it), "
            f"cost ${use.get('cost') or 0:.4f}")
        run.write(os.path.join(home, f"turn{turn}_message.txt"), message)
        run.write(os.path.join(home, f"turn{turn}_answer.txt"), answer)
        if left() <= 0:
            # the answer came after the time was up: it is not used
            check.update({"writer": use, "applied": 0, "changed": False,
                          "needs": [], "late": True})
            time_up(f"while the writer answered turn {turn}")
            break
        rewrite = own_broken and turn == 2
        if rewrite:
            # the broken test is taken away, so a block that makes the file
            # again can be applied; without such a block it is put back below
            os.remove(os.path.join(repo, own_path))
        before_writing(args, answer)
        applied, problems = run.apply_edits(repo, answer, touched, created)
        # in a repair turn an answer without edit blocks is allowed
        problems = [x for x in problems
                    if x.get("error") != "No edit block was found in the answer."]
        deleted, more = delete_files(repo, answer, touched, created)
        problems += more
        rewritten = False
        if own_path:
            # the own test stays as it was written, and out of the patch
            own_full = os.path.join(repo, own_path)
            if rewrite and os.path.isfile(own_full) \
                    and run.read(own_full) != own_text:
                # written again, as asked: this is the test from now on
                own_text = run.read(own_full)
                own_diff = own_diff_of(args, repo, own_path)
                rewritten = True
                applied -= 1
                say(f"    own test: written again ({len(own_text):,} characters)")
            elif own_path in touched or not os.path.isfile(own_full) \
                    or run.read(own_full) != own_text:
                run.write(own_full, own_text)
                if not rewrite or own_path in touched:
                    problems.append({"file": own_path, "error":
                                     "This is the test file. It was not "
                                     "changed: it stays as you wrote it."})
            touched.discard(own_path)
            created.discard(own_path)
        for path in deleted:
            say(f"    deleted: {path}")
        new = patch_of(args, repo, touched, created)
        needs = read_needs(answer) if turn == 2 else []
        check.update({"writer": use, "applied": applied,
                      "changed": new != cur, "needs": needs,
                      "own_rewritten": rewritten})
        if new == cur and not needs and not (problems and turn == 2) \
                and not rewritten:
            say(f"  turn {turn}: the writer changed nothing"
                + (f" ({len(problems)} block(s) could not be applied)"
                   if problems else ""))
            break
        say(f"  turn {turn}: {applied} edit(s) applied, {len(problems)} "
            f"could not be applied, {len(needs)} thing(s) asked for")
        extra = ""
        if needs:
            extra, asked = fetch_needs(args, repo, needs, say)
            check["fetched"] = asked
        cur, notes = new, prose(answer)
        cur_file = os.path.join(home, f"after_turn{turn}.patch")
        run.write(cur_file, cur)

    out["writer_calls"] = sum(1 for c in out["turns"] if c.get("writer"))
    out["agent_secs"] = round(min(spent(), budget) if out["out_of_time"] else spent(), 1)
    out["budget_secs"] = budget if budget != float("inf") else None
    say(f"  the agent's time on this task: {minutes(out['agent_secs'])}"
        + (f" of {minutes(budget)}" if out["budget_secs"] else ""))
    return first, first_file, cur, cur_file


def one_task(args, task, say):
    home = os.path.join(args.work, task)
    out_file = os.path.join(home, "test_check.json")
    if os.path.exists(out_file) and not args.dry:
        return run.load(out_file)
    repo = os.path.join(home, "repo")
    task_text = run.task_text(args.bench, task)
    # The benchmark's budget for the agent's work on a task. The clock runs
    # from the moment the repository is there: the evidence, every writer
    # call, every check between the turns, and the waiting between them.
    # It does not run while the judge grades. When the time is up, the
    # patch as it stands goes to the judge, as the benchmark's protocol says.
    budget = agent_budget(args.bench, task)
    clock = {"start": time.time(), "paused": 0.0}
    spent = lambda: time.time() - clock["start"] - clock["paused"]
    left = lambda: budget - spent()
    if args.fresh:
        # the task from zero: the repository, the evidence, turn 1
        os.makedirs(home, exist_ok=True)
        shutil.rmtree(repo, ignore_errors=True)
        run.copy_repo(task, repo)
        clock["start"] = time.time()
        ev_text, touched, created, problems, turn1 = first_turn(
            args, task, home, repo, task_text, say, clock)
        first_res = run.load(os.path.join(home, "evidence.json"), {}) or {}
        turn1["secs"] = round(spent(), 1)
        turn1["cost"] = (turn1["evidence"].get("cost") or 0) \
            + (turn1["writer"].get("cost") or 0)
        out = {"task": task, "before_verdict": "not judged", "turn1": turn1,
               "changed": sorted(touched)}
    else:
        # from the turn 1 that a finished run saved
        src = os.path.join(args.results, task)
        state = run.load(os.path.join(src, "state.json"), {}) or {}
        patch = os.path.join(src, "turn2.patch" if state.get("turn2") else "turn1.patch")
        if not os.path.exists(patch) or not run.read(patch).strip():
            say("  no patch saved for this task: left out")
            return None
        os.makedirs(home, exist_ok=True)
        run.copy_repo(task, repo)
        run.sh(["git", "-C", repo, "reset", "--hard", "-q"])
        run.sh(["git", "-C", repo, "clean", "-fdq"])
        touched = set(state.get("touched") or [])
        created = set(state.get("created") or [])
        problems = []
        out = {"task": task, "before_verdict": verdict(state),
               "changed": sorted(touched)}
        if args.dry:
            out["tests"] = affected_tests(repo, sorted(touched))
            say(f"  changed files: {len(touched)} | tests of the repository that "
                f"touch them: {len(out['tests'])}")
            for t in out["tests"]:
                say(f"    {t}")
            return out
        got = run.sh(["git", "-C", repo, "apply", "--whitespace=nowarn", patch])
        if got.returncode != 0:
            got = run.sh(["patch", "-p1", "-d", repo, "-i", patch])
        if got.returncode != 0:
            say("  STOPPED on this task: the patch did not apply to the copy")
            return None
        first_res = run.load(os.path.join(src, "evidence.json"), {}) or {}
        ev_text, _ = run.evidence_text(repo, first_res)
        # turn 1 was made by the finished run: the time it took there
        clock["start"] = time.time() - (
            ((state.get("evidence") or {}).get("secs") or 0)
            + ((state.get("turn1") or {}).get("writer") or {}).get("secs", 0))
    first, first_file, cur, cur_file = work(
        args, task, home, repo, task_text, budget, clock, ev_text, touched,
        created, problems, out, first_res, say)
    if args.fresh and args.judge_turn1:
        # the patch of turn 1, graded for the record only: now, when the
        # agent's work is over, so the grading stands between no two turns
        say("  judging turn 1…")
        out["judge_turn1"] = run.judge(args.bench, task, first_file,
                                       os.path.join(home, "turn1_judge.log"))
        out["before_verdict"] = out["judge_turn1"]["result"]
    if cur == first and out["before_verdict"] != "not judged":
        out["after_verdict"] = out["before_verdict"]
        out["end"] = ("nothing to repair" if not out["writer_calls"]
                      else "the writer changed nothing")
        say(f"  {out['before_verdict']} → {out['after_verdict']}  "
            "(the patch of turn 1 was not changed, so its verdict stands)")
    else:
        say("  judging…")
        out["judge"] = run.judge(args.bench, task, cur_file,
                                 os.path.join(home, "final_judge.log"))
        out["after_verdict"] = out["judge"]["result"]
        out["end"] = "judged again"
        say((f"  {out['before_verdict']} → " if out["before_verdict"]
             != "not judged" else "  RESULT: ") + f"{out['after_verdict']}  "
            f"(repair turns: {out['writer_calls']})")
    run.write(out_file, json.dumps(out, indent=1))
    shutil.rmtree(repo, ignore_errors=True)
    return out


def parser():
    """The frame's options, with their defaults."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default=os.path.expanduser("~/swebench-pro-opus"),
                    help="the folder of the finished run (only read)")
    ap.add_argument("--work", default=os.path.expanduser("~/swebench-pro-testcheck"))
    ap.add_argument("--bench", default=os.path.expanduser("~/SWE-bench_Pro-os"))
    ap.add_argument("--only", default="",
                    help="only the tasks whose name contains this text")
    ap.add_argument("--passed", action="store_true",
                    help="the tasks that passed (default: the ones that did not)")
    ap.add_argument("--whole", action="store_true",
                    help="run the repository's whole test suite (as the "
                         "benchmark's script defines it), not only the "
                         "tests that touch the changed files")
    ap.add_argument("--review", action="store_true",
                    help="turn 2 always runs, as a second look: also when "
                         "the checks found nothing, the writer may finish "
                         "what the task asks for and is not done, and may "
                         "ask for code it was not shown")
    ap.add_argument("--fresh", action="store_true",
                    help="every task from zero, in one go: the repository, "
                         "the evidence, turn 1, the checks, turns 2 and 3, "
                         "the judge. --results is not read. Turn 1 writes "
                         "the provider's cache and turns 2 and 3 read it")
    ap.add_argument("--judge-turn1", action="store_true",
                    help="with --fresh: also judge the patch of turn 1, so "
                         "the summary can say what the later turns gained "
                         "and lost (one more test run per task)")
    ap.add_argument("--first-reasoning", default=None,
                    help="the reasoning of turn 1 and of the own-test call, "
                         "when it should differ from --reasoning (which then "
                         "holds for turns 2 and 3 only). For example: "
                         "--first-reasoning none --reasoning medium")
    ap.add_argument("--own-test", action="store_true",
                    help="after turn 1, one more writer call: a test file "
                         "of the writer's own for what the task asks. It "
                         "is run with the other checks, and what fails goes "
                         "to turns 2 and 3. It is never part of the patch")
    ap.add_argument("--test-evidence", action="store_true",
                    help="with --own-test: before the test is written, one "
                         "more question to the evidence engine, for the "
                         "repository's existing tests and fixtures around "
                         "what turn 1 changed. The pieces go to the "
                         "test-writing call only")
    ap.add_argument("--dry", action="store_true",
                    help="only show which tests the rule picks; run nothing")
    ap.add_argument("--jobs", type=int, default=3,
                    help="tasks worked on at the same time")
    ap.add_argument("--drop-images", action="store_true")
    ap.add_argument("--url", default="",
                    help="the rogue-protector service (the evidence engine)")
    ap.add_argument("--model", default="anthropic/claude-opus-5.5")
    ap.add_argument("--reasoning", default="low")
    ap.add_argument("--think-limit", type=int, default=100000)
    ap.add_argument("--discovered", default="",
                    help="find and run the tests through test discovery: the "
                         "folder where the test command of each repository "
                         "is saved. The tests then run with no network; the "
                         "command is found, and a failed run is read, by "
                         "--test-model (discovered_tests.py)")
    ap.add_argument("--one-turn", action="store_true",
                    help="no tests at all: turn 1 is the whole change. No "
                         "test discovery, no own test, no check and no "
                         "later turn")
    ap.add_argument("--test-command", default="",
                    help="with --discovered: the test command is given, not "
                         "looked for: one bash command with {files} in it "
                         "where the test files go. The test model only "
                         "writes the two small files for its check")
    ap.add_argument("--test-matches", default="",
                    help="with --test-command: a regular expression: the "
                         "paths of the test files that command is for")
    ap.add_argument("--test-model", default="deepseek/deepseek-v4.1-flash-1017",
                    help="with --discovered: the cheap model that finds the "
                         "test command and reads a failed run (any model on "
                         "OpenRouter)")
    ap.add_argument("--test-reasoning", default="high")
    ap.add_argument("--test-limit", type=int, default=0,
                    help="token limit of one call of the test model. 0 (the "
                         "default): the model's own maximum, as OpenRouter "
                         "lists it")
    return ap


def main():
    args = parser().parse_args()
    args.discovered = os.path.expanduser(args.discovered)
    if args.test_command:
        if not args.discovered or "{files}" not in args.test_command:
            sys.exit("--test-command goes with --discovered and must contain "
                     "the text {files}")
        try:
            re.compile(args.test_matches)
        except re.error as e:
            sys.exit(f"--test-matches is not a valid regular expression: {e}")
        if not args.test_matches.strip():
            sys.exit("--test-command needs --test-matches: which files are "
                     "tests of that kind")
    if args.fresh and (args.dry or args.passed):
        sys.exit("--fresh starts every task from zero: it does not go with "
                 "--dry or --passed")
    args.key = None if args.dry else run.writer_key()
    if not args.url:
        # rogue-mini has the evidence engine inside: it is started for this
        # run on a free port and stopped when the run ends
        # (src/rp_agent/engine.py). --url uses another engine instead.
        from rp_agent import engine
        args.url = engine.start()
    # --only: one text, or several with commas between them; a task is taken
    # when its name contains any of them
    picks = [x.strip() for x in args.only.split(",") if x.strip()]
    wanted = lambda t: not picks or any(x in t for x in picks)
    tasks = []
    if args.fresh:
        tasks = [t for t in run.pick_tasks(args.bench, None) if wanted(t)]
    else:
        for t in sorted(os.listdir(args.results)):
            sf = os.path.join(args.results, t, "state.json")
            if wanted(t) and os.path.exists(sf):
                if (verdict(run.load(sf, {}) or {}) == "PASSED") == args.passed:
                    tasks.append(t)
    print(f"{len(tasks)} task(s), {args.jobs} at a time.", flush=True)
    lock, done, outs = threading.Lock(), [0], []

    def work(task):
        lines = []
        try:
            out = one_task(args, task, lines.append)
        except Exception as e:
            lines.append(f"  STOPPED on this task: {e}")
            out = None
        if args.drop_images:
            run.sh(["docker", "rmi", "-f", run.IMAGE + task])
        with lock:
            done[0] += 1
            print(f"[{done[0]}/{len(tasks)}] {task}\n" + "\n".join(lines), flush=True)
            if out:
                outs.append(out)

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.jobs) as pool:
        list(pool.map(work, tasks))

    n = lambda f: sum(1 for o in outs if f(o))
    print(f"\n{len(outs)} task(s) done.")
    if args.dry:
        print(f"  no test of the repository touches the changed files: {n(lambda o: not o['tests'])}")
        print(f"  tasks with at least one such test: {n(lambda o: o['tests'])}")
        return
    first = lambda o: (o.get("turns") or [{}])[0]
    print(f"  after turn 1, the changes broke a test:        {n(lambda o: first(o).get('broke'))}")
    print(f"  after turn 1, a file stopped parsing:          {n(lambda o: first(o).get('compile_errors'))}")
    print(f"  after turn 1, nothing to repair:               {n(lambda o: o.get('end') == 'nothing to repair')}")
    print(f"      of those: no test touches the changed files  {n(lambda o: o.get('end') == 'nothing to repair' and 'no test' in first(o).get('note', ''))}")
    print(f"      of those: the test run could not be read     {n(lambda o: o.get('end') == 'nothing to repair' and 'could not be read' in first(o).get('note', ''))}")
    print(f"  repair asked, the writer changed nothing:      {n(lambda o: o.get('end') == 'the writer changed nothing')}")
    asks = [c for o in outs for c in (o.get("turns") or []) if c.get("needs")]
    print(f"  tasks where the writer asked for more code:    {len(asks)}"
          f"  ({sum(len(c['needs']) for c in asks)} thing(s) asked for)")
    judged = [o for o in outs if o.get("end") == "judged again"]
    was = lambda o: o["before_verdict"] == "PASSED"
    now = lambda o: o["after_verdict"] == "PASSED"
    print(f"  repaired and judged again:                     {len(judged)}"
          f"  (with one repair turn: {sum(1 for o in judged if o['writer_calls'] == 1)}, "
          f"with two: {sum(1 for o in judged if o['writer_calls'] == 2)})")
    print(f"      failed → passed (gained): {sum(1 for o in judged if not was(o) and now(o))}")
    print(f"      failed → failed:          {sum(1 for o in judged if not was(o) and not now(o))}")
    print(f"      passed → failed (lost):   {sum(1 for o in judged if was(o) and not now(o))}")
    print(f"      passed → passed:          {sum(1 for o in judged if was(o) and now(o))}")
    # ── the two sets of numbers: turn 1 alone, and the end ──────────────
    def mean(values):
        """The average of the values that were recorded (a task finished by
        an earlier version of this script has none)."""
        values = [v for v in values if v is not None]
        return sum(values) / len(values) if values else 0.0

    def numbers(group):
        """Accuracy, time and cost of a group of finished tasks: after turn
        1 alone, and at the end."""
        got = {"tasks": len(group)}
        t1 = [o for o in group if o.get("judge_turn1")]
        if t1:
            got["turn1"] = {
                "judged": len(t1), "passed": sum(1 for o in t1 if was(o)),
                "secs_a_task": mean([o["turn1"].get("secs") for o in t1]),
                "cost_a_task": mean([o["turn1"].get("cost") for o in t1])}
        end = [o for o in group if o.get("after_verdict") in ("PASSED", "FAILED")]
        if end:
            cost = task_cost
            got["end"] = {
                "judged": len(end), "passed": sum(1 for o in end if now(o)),
                "secs_a_task": mean([o.get("agent_secs") for o in end]),
                "longest_secs": max([o.get("agent_secs") or 0 for o in end]),
                "cost_a_task": sum(cost(o) for o in end) / len(end),
                "cost": sum(cost(o) for o in end),
                "out_of_time": sum(1 for o in end if o.get("out_of_time")),
                "writer_calls": sum((1 if o.get("turn1") else 0)
                                    + (1 if o.get("own_test") else 0)
                                    + (o.get("writer_calls") or 0) for o in end)}
        if t1:
            got["gained"] = sum(1 for o in t1 if not was(o) and now(o))
            got["lost"] = sum(1 for o in t1 if was(o) and not now(o))
        return got

    def show(name, got):
        print(f"  {name}: {got['tasks']} task(s)")
        if got.get("turn1"):
            a = got["turn1"]
            print(f"      turn 1 alone:  passed {a['passed']} of {a['judged']} "
                  f"({100 * a['passed'] / a['judged']:.1f}%) | "
                  f"{a['secs_a_task']:.1f}s a task | ${a['cost_a_task']:.4f} a task")
        if got.get("end"):
            b = got["end"]
            print(f"      at the end:    passed {b['passed']} of {b['judged']} "
                  f"({100 * b['passed'] / b['judged']:.1f}%) | "
                  f"{b['secs_a_task']:.1f}s a task (longest {minutes(b['longest_secs'])}) | "
                  f"${b['cost_a_task']:.4f} a task")
        if "gained" in got:
            print(f"      the later turns: gained {got['gained']}, lost {got['lost']}"
                  + (f" | used the whole time budget: {got['end']['out_of_time']}"
                     if got.get("end") else ""))

    total = numbers(outs)
    repos = {}
    for o in outs:
        name = next((r for r in run.REPOS
                     if o["task"].startswith("instance_" + r + "-")), "other")
        repos.setdefault(name, []).append(o)
    print("\nThe numbers (time = the agent's time on a task, of the "
          "benchmark's budget; the judge's time is not in it):")
    show("ALL", total)
    by_repo = {r: numbers(g) for r, g in sorted(repos.items())}
    if len(by_repo) > 1:
        for r, got in by_repo.items():
            show(r, got)
    if total.get("end"):
        print(f"  cost of all {total['end']['judged']} judged task(s): "
              f"${total['end']['cost']:.2f} in {total['end']['writer_calls']} "
              f"writer call(s), evidence and searches included")
    calls = [o["turn1"]["writer"] for o in outs if o.get("turn1")] \
        + [o["own_test"]["writer"] for o in outs if o.get("own_test")] \
        + [c["writer"] for o in outs for c in (o.get("turns") or []) if c.get("writer")]
    own = [o for o in outs if (o.get("own_test") or {}).get("path")]
    if any(o.get("own_test") for o in outs):
        firsts = [(o.get("turns") or [{}])[0] for o in own]
        print(f"  own test: written in {len(own)} task(s) | gave a result in "
              f"{sum(1 for c in firsts if c.get('own_seen'))} | failed a check "
              f"after turn 1 in {sum(1 for c in firsts if c.get('own_failed'))}")
    readers = [c["reader"] for o in outs for c in (o.get("turns") or [])
               if c.get("reader")]
    found = [o["discovery"] for o in outs
             if (o.get("discovery") or {}).get("model_calls")]
    if found:
        print(f"  test discovery ({args.test_model}): run in {len(found)} "
              f"task(s), accepted in {sum(1 for d in found if d.get('accepted'))}"
              f" | {sum(d['model_calls'] for d in found)} call(s), "
              f"${sum(d.get('cost') or 0 for d in found):.4f}, counted in the "
              "cost above")
    parts = [(o["task"], x["what"]) for o in outs
             for x in (o.get("discovery") or {}).get("left_out") or []]
    if parts:
        print(f"  a part of the saved test command was left out in "
              f"{len({t for t, _ in parts})} task(s), because it did not hold "
              "on their code. The test files it takes were not run there:")
        for task, what in parts:
            print(f"      {what}: {task}")
    ends = [(o["task"], o["discovery"]["clean_end"]) for o in outs
            if (o.get("discovery") or {}).get("clean_end")]
    if ends:
        fixed = [t for t, c in ends if c.get("accepted")]
        still = [t for t, c in ends if c.get("stays")]
        print(f"  test commands that did not end cleanly (exit not 0 with no "
              f"failed test, on the original code): looked at in {len(ends)} "
              f"task(s) | {sum(c['model_calls'] for _, c in ends)} call(s), "
              f"${sum(c.get('cost') or 0 for _, c in ends):.4f}, counted in "
              "the cost above")
        if fixed:
            print(f"      replaced by a command that ends cleanly: in "
                  f"{len(fixed)} task(s)")
        if still:
            print(f"      NOT replaced, the command stayed as it was: in "
                  f"{len(still)} task(s):")
            for name in still:
                print(f"          {name}")
    bare = [o["task"] for o in outs
            if o.get("discovery") and not o["discovery"].get("accepted", True)]
    if bare:
        print(f"  WITHOUT the repository's tests: {len(bare)} task(s). Test "
              "discovery was not accepted in them, so no test of the "
              "repository was run on their changes:")
        for name in bare:
            print(f"      {name}")
    if readers:
        print(f"  reading failed test runs ({args.test_model}): "
              f"{sum(r['calls'] for r in readers)} call(s), "
              f"${sum(r['cost'] for r in readers):.4f}, counted in the cost above")
    if calls:
        print(f"  tokens the writer read: {sum((u.get('input') or 0) for u in calls):,}"
              f", of them from the cache: {sum((u.get('cached_tokens') or 0) for u in calls):,}")
    # ── the index: what its one position costs in time ───────────────────
    timed = [e for e in ((o.get("turn1") or {}).get("evidence") or {}
                         for o in outs)
             if (e.get("index") or {}).get("cut_secs") is not None
             and e["index"].get("semble_secs") is not None
             and e.get("secs") is not None]
    if timed:
        both = [e["index"]["cut_secs"] + e["index"]["semble_secs"] for e in timed]
        engine = sum(e["secs"] for e in timed)
        total["index"] = {
            "tasks": len(timed), "secs_a_task": sum(both) / len(both),
            "cut_secs_a_task": sum(e["index"]["cut_secs"] for e in timed) / len(timed),
            "semble_secs_a_task": sum(e["index"]["semble_secs"] for e in timed) / len(timed),
            "longest_secs": max(both), "secs": sum(both),
            "share_of_evidence_time": sum(both) / engine if engine else None}
        a = total["index"]
        print(f"  index (one position, built for each repository folder): "
              f"{a['secs_a_task']:.2f}s a task ({a['cut_secs_a_task']:.2f}s the "
              f"files cut + {a['semble_secs_a_task']:.2f}s Semble), longest "
              f"{a['longest_secs']:.2f}s | {a['secs']:.1f}s in all, "
              + (f"{100 * a['share_of_evidence_time']:.1f}% of the evidence's time"
                 if engine else "") + f" | {len(timed)} of {len(outs)} task(s)")
    run.write(os.path.join(args.work, "summary_numbers.json"),
              json.dumps({"all": total, "by_repository": by_repo}, indent=1))
    print("Saved: " + args.work)


if __name__ == "__main__":
    main()