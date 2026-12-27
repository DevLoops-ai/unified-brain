"""The frame's test steps, done through test discovery (--discovered).

What changes against the frame's own checks, and nothing else:

  - the command that runs the tests is not the benchmark's run_script.sh.
    It is found for the repository by the cheap model (--test-model) in at
    most three turns, each a new message, and it is accepted only after a
    check with no model involved (rp_agent/discovery.py: a passing test
    file, a failing one, both, and a test of the repository);
  - the tests run in a container with no network (the benchmark's rule for
    the agent's time), started through mini-swe-agent's Docker class;
  - what a run printed is not read by a reader of ours for each test
    runner. The exit code says whether the run passed. Only when a run
    fails, the cheap model is asked one question in one new message: which
    failures are new, and which lines of the output belong to each. It
    writes nothing for the writer: our code copies the lines it points at,
    so the writer reads the runner's own text. When its answer cannot be
    used, the writer gets the whole output instead.

No call here has a conversation: every call is one new message.

The writer's own test is run by itself, after the repository's tests, so
its result is never mixed with theirs.
"""

import concurrent.futures
import json
import math
import os
import re
import shlex
import threading
import urllib.parse
import urllib.request
import time

from rp_agent.frame import swebench_pro_run as run

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
APPLY = ("git apply --verbose /tmp/replay.patch || "
         "git apply --3way /tmp/replay.patch || "
         "patch --fuzz=3 -p1 -i /tmp/replay.patch")

READER_SYSTEM = ("You read what test runs printed. You answer with JSON "
                 "only, with no other text.")

READER_BOTH = """A test command was run twice on the same test files: once on \
the original code, and once on the code after a change.

## The run on the original code (exit code {e0})

{original}

## The run on the changed code (exit code {e1}), each line with its number

{now}

## What to answer

List every test that fails in the run on the changed code and did NOT fail \
in the run on the original code. A test that fails in both runs is not \
listed. If the run on the changed code did not get as far as running the \
tests (for example an import error, a syntax error, a missing module), and \
the run on the original code did, list one entry for that, with "test" \
saying in a few words what stopped it.

For each entry give the lines of the run on the changed code that hold \
everything printed about that failure: its error message and its trace. \
Give them as ranges of the line numbers shown.

Answer with JSON only, in this form (an empty list when nothing fails newly):

{{"new_failures": [{{"test": "the name of the test as the runner prints it", \
"lines": [[first, last], [first, last]]}}]}}"""

READER_OWN = """A new test file ({path}) was run by itself. The run ended \
with exit code {e1}.

## The run, each line with its number

{now}

## What to answer

"could_run": false when the test file could not be loaded at all (for \
example an import error, a syntax error, or the runner did not find the \
file), so that none of its tests ran; true otherwise.

"failures": every test of this file that fails. When "could_run" is false: \
one entry, with "test" saying in a few words what stopped the file.

For each entry give the lines of the run that hold everything printed about \
it: its error message and its trace. Give them as ranges of the line \
numbers shown.

Answer with JSON only, in this form:

{{"could_run": true, "failures": [{{"test": "the name of the test as the \
runner prints it", "lines": [[first, last], [first, last]]}}]}}"""

READER_CLEAN = """A test command was run on test files of a repository, on \
its unchanged code. The run ended with exit code {e0}.

## The run, each line with its number

{now}

## What to answer

"ran": true when the tests of these files were run and the run printed their \
results; false when the run did not get as far as running them (for example \
an import error, a syntax error, a missing module, or the runner did not \
find the files).

"failures": every test that fails or ends with an error in this run, by the \
name the runner prints. An empty list when no test failed.

Answer with JSON only, in this form:

{{"ran": true, "failures": ["the name of a test"]}}"""

NEW_TEST_RULES = """

## Where a new test file goes in this repository

{rules}

A test file that is put somewhere else, or named another way, is not found \
by the test runner."""


def repo_of(task):
    """instance_NodeBB__NodeBB-<commit>-v… → NodeBB__NodeBB"""
    m = re.match(r"instance_(.+?)-[0-9a-f]{40}", task)
    return m.group(1) if m else None


def runner_of(runners, path):
    """The first runner whose "matches" takes this test file, or None."""
    return next((i for i, r in enumerate(runners) if r["rule"].search(path)), None)


def new_test_rules(runners):
    """For the writer, when it writes its own test: where a new test file
    goes, as test discovery found it."""
    if not runners:
        return ""
    return NEW_TEST_RULES.format(rules="\n".join(
        f"- {r['what']}: {r['new_test_rule']}" for r in runners))


def with_files(command, files):
    return command.replace("{files}", " ".join(shlex.quote(f) for f in files))


def container(task, limit, place=None):
    """Where a command runs. A benchmark task: a container of the task's
    image, with no network; one command may run `limit` seconds. The user's
    own repository (`place`): its working folder on this machine, put back
    to the state before the change for as long as it is open."""
    if place:
        return place.open(limit)
    from rp_agent.discovery import open_container
    return open_container(run.IMAGE + task, int(max(1, limit)))


def run_command(env, command, seconds=None):
    """(exit code, what it printed, seconds, stopped for its time).
    `seconds`: the most this one command may run (None: the limit the
    environment was opened with). In a container the command is stopped
    inside it, so nothing of it is left running there."""
    from minisweagent.exceptions import Submitted
    t0 = time.time()
    try:
        if seconds is None:
            res = env.execute({"command": command})
        elif hasattr(env, "place"):         # the user's own folder
            res = env.execute({"command": command}, timeout=seconds)
        else:
            res = env.execute({"command": (
                f"timeout -k 10 {max(1, math.ceil(seconds))}s bash -c "
                + shlex.quote(command))})
    except Submitted:
        res = {"output": "", "returncode": -1, "exception_info": "hand-in line"}
    out = ANSI.sub("", res.get("output") or "")
    stopped = res["returncode"] == 124 or bool(res.get("exception_info"))
    return res["returncode"], out, round(time.time() - t0, 1), stopped


# ── reading a failed run: the cheap model points, our code copies ─────────────

def numbered(text):
    lines = text.splitlines()
    width = len(str(len(lines)))
    return "\n".join(f"{n:>{width}}| {line}" for n, line in enumerate(lines, 1))


def copied(text, ranges):
    """The lines of `text` in the ranges [[first, last], …], or None when a
    range is not one of this text."""
    lines = text.splitlines()
    picked = []
    for r in ranges or []:
        if not (isinstance(r, list) and len(r) == 2
                and all(isinstance(x, int) for x in r)
                and 1 <= r[0] <= r[1] <= len(lines)):
            return None
        picked.append("\n".join(lines[r[0] - 1:r[1]]))
    return "\n[…]\n".join(picked) if picked else None


_MODEL_LIMITS = {}


def model_limit(model):
    """The most tokens one answer of this model may have, as OpenRouter
    lists it for the model (top_provider.max_completion_tokens of its
    models list). None when OpenRouter names no number for the model, or
    the list cannot be read: the call is then sent with no limit of ours,
    and the provider's own holds."""
    if model not in _MODEL_LIMITS:
        found, url = None, "https://openrouter.ai/api/v1/models"
        try:
            while url and found is None:
                with urllib.request.urlopen(url, timeout=60) as r:
                    page = json.loads(r.read().decode("utf-8"))
                for m in page.get("data") or []:
                    if m.get("id") == model:
                        found = (m.get("top_provider") or {}).get(
                            "max_completion_tokens") or 0
                        break
                url = urllib.parse.urljoin(url, (page.get("links") or {}).get("next") or "") \
                    if (page.get("links") or {}).get("next") else None
        except Exception:
            return None                     # not kept: the next call asks again
        _MODEL_LIMITS[model] = found or None
    return _MODEL_LIMITS[model]


def worth_trying_again(error):
    """A failed call is sent again unless the provider refused the request
    itself: a refusal with a 4xx code says the same request will be refused
    again (a wrong key, an unknown model, a message that is too long). The
    exceptions: no credit (402), too slow (408) and too many calls (429)
    pass with time."""
    m = re.search(r"was refused \((\d{3})\)", str(error))
    return not (m and m.group(1).startswith("4")
                and m.group(1) not in ("402", "408", "429"))


def ask_reader(args, base, message, system=READER_SYSTEM, left=None):
    """One call of the cheap model, with one new message: (the JSON it
    answered or None, the call's record). A call that fails for the
    connection or the provider's load is sent again for as long as the
    task has time (`left`: seconds; None: no limit of time, the user stops
    it): after 15 seconds, then every 60."""
    class Model:
        model = args.test_model
        provider = getattr(args, "test_provider", "")    # Settings: "" = OpenRouter
        api = getattr(args, "test_api", "")
        api_key = getattr(args, "test_api_key", "")
        temperature = getattr(args, "test_temperature", 0.2)
    t0, tries = time.time(), 0
    # not OpenRouter: its list does not know this model, so no limit of ours
    # is sent
    limit = None if Model.provider else args.test_limit or model_limit(args.test_model)
    while True:
        tries += 1
        try:
            text, use = run.ask_writer(
                args.key, Model, [{"role": "system", "content": system},
                                  {"role": "user", "content": message}],
                base + "_thinking.txt", args.test_reasoning, limit)
            break
        except Exception as e:              # the call itself failed
            text, use = "", {"cost": 0, "error": str(e)[:300]}
            wait = 15 if tries == 1 else 60
            if not worth_trying_again(e) or (left is not None and left() <= wait):
                break
            print(f"  [{time.strftime('%H:%M:%S')}] a call of the test model "
                  f"failed ({str(e)[:160]}). It is sent again in {wait}s.",
                  flush=True)
            time.sleep(wait)
    use["secs"] = round(time.time() - t0, 1)
    use["tries"] = tries
    run.write(base + "_message.txt", message)
    run.write(base + "_answer.txt", text)
    start = text.find("{")
    try:
        got, _ = json.JSONDecoder().raw_decode(text[start:]) if start >= 0 \
            else (None, 0)
    except ValueError:
        got = None
    return (got if isinstance(got, dict) else None), use


def entries(got, key, text):
    """[(test name, its lines copied from `text`)] from the reader's answer,
    or None when the answer cannot be used as it is."""
    items = (got or {}).get(key)
    if not isinstance(items, list):
        return None
    out = []
    for it in items:
        if not isinstance(it, dict) or not str(it.get("test") or "").strip():
            return None
        lines = copied(text, it.get("lines"))
        if lines is None:
            return None
        out.append((str(it["test"]).strip(), lines))
    return out


def asked(args, base, message, key, text, usable, left=None):
    """The reader's answer: (answer, its entries or None when the answer
    cannot be used, the record of the call). It is asked once; an answer
    that cannot be used sends the whole output to the writer instead."""
    got, use = ask_reader(args, base, message, left=left)
    found = entries(got, key, text)
    if found is not None and usable(got, found):
        return got, found, [use]
    return None, None, [use]


def read_both(args, base, what, e0, o0, e1, o1, left=None):
    """The new failures of a run that fails now. Returns (names, details,
    how it was read, the records of the reader's calls)."""
    message = READER_BOTH.format(
        e0=e0, e1=e1, now=numbered(o1),
        original=o0 if e0 != 0 else "(Every chosen test passed. The output "
                                    "is not shown.)")
    # passing before and failing now, with no failure named: not believed
    _, found, uses = asked(args, base, message, "new_failures", o1,
                           lambda got, found: bool(found) or e0 != 0, left)
    if found is None:
        whole = o1 if e0 == 0 else (
            o1 + "\n\n(The same command on the original code ended with exit "
                 f"code {e0} too. It printed:)\n\n" + o0)
        return ([f"the run of the {what} fails now (exit code {e1}); its "
                 "output is below"], whole, "whole output", uses)
    return ([n for n, _ in found],
            "\n\n".join(f"{n}\n{lines}" for n, lines in found), "reader", uses)


def read_own(args, base, path, e1, o1, left=None):
    """The failures of the own test. Returns (names, details, could the
    file be run, how it was read, the records of the reader's calls)."""
    got, found, uses = asked(
        args, base, READER_OWN.format(path=path, e1=e1, now=numbered(o1)),
        "failures", o1,
        lambda got, found: bool(found) and isinstance(got.get("could_run"), bool),
        left)
    if found is None:
        return ([f"{path} fails (exit code {e1}); its output is below"], o1,
                True, "whole output", uses)
    return ([n for n, _ in found],
            "\n\n".join(f"{n}\n{lines}" for n, lines in found),
            got["could_run"], "reader", uses)


def groups_of(runners, tests):
    """{index of a runner: the test files of `tests` it takes}."""
    groups = {}
    for f in tests:
        i = runner_of(runners, f)
        if i is not None:
            groups.setdefault(i, []).append(f)
    return groups


def original_runs(args, task, runners, groups, key, cache, home, left, limit):
    """The repository's tests on the original code, once for a set of test
    files: kept in `cache` and written to a log."""
    env = container(task, min(limit, left()), getattr(args, "place", None))
    try:
        cache[key] = {}
        for i, files in groups.items():
            cache[key][i] = run_command(
                env, with_files(runners[i]["command"], files))
            if cache[key][i][3] or left() <= 0:
                break
    finally:
        env.cleanup()
    run.write(os.path.join(home, f"tests_original_{len(cache)}.log"),
              "\n\n".join(f"### {runners[i]['what']}: exit {r[0]} ({r[2]}s)\n{r[1]}"
                          for i, r in cache[key].items()))


# ── the check after a turn ────────────────────────────────────────────────────

def check(args, task, runners, tests, own_path, patch_text, cache, home, turn,
          left, limit, say, added=()):
    """Runs the repository's tests that touch the changed files (`tests`)
    on the original code and on the patched code, and the own test on the
    patched code. `cache`: the runs on the original code already made.
    Returns what the frame needs:
      broke, details        the new failures and what was printed about them
      note                  said when there is nothing to report
      own_seen, own_failed, own_details, own_broken
      timeout               a run was stopped for its time
      reader                {"calls", "cost"} of the cheap model
      runs, no_runner, cannot_run   for the record
    `added`: test files the change itself adds. They are run on the changed
    code only (added_failed, added_details)."""
    t = turn - 1
    place = getattr(args, "place", None)
    blocked_before = place.blocked if place else 0
    out = {"broke": [], "details": "", "note": "", "own_seen": False,
           "own_failed": [], "own_details": "", "own_broken": False,
           "timeout": False, "reader": {"calls": 0, "cost": 0.0},
           "runs": [], "no_runner": [], "added_failed": [],
           "added_details": ""}
    added_groups = {}
    for f in added:
        i = runner_of(runners, f)
        if i is not None:
            added_groups.setdefault(i, []).append(f)
        else:
            say(f"    (the added test file {f} is not run: no test command of "
                "this repository takes a file at its path)")
    groups = {}
    cannot = runners[0]["cannot"] if runners else []
    out["cannot_run"] = []
    for f in tests:
        i = runner_of(runners, f)
        if i is not None:
            groups.setdefault(i, []).append(f)
        elif any(c["rule"].search(f) for c in cannot):
            out["cannot_run"].append(f)
        else:
            out["no_runner"].append(f)
    if out["cannot_run"]:
        say(f"    ({len(out['cannot_run'])} of the {len(tests)} test file(s) "
            "left out: test discovery found that they cannot run here)")
    own_runner = runner_of(runners, own_path) if own_path else None
    if out["no_runner"]:
        say(f"    ({len(out['no_runner'])} of the {len(tests)} test file(s) "
            "left out: no test command of this repository takes them)")

    def reader_used(uses):
        out["reader"]["calls"] += len(uses)
        out["reader"]["cost"] += sum(u.get("cost") or 0 for u in uses)

    # the repository's tests on the original code (once for a set of files)
    key = tuple(tests)
    if groups and key not in cache:
        original_runs(args, task, runners, groups, key, cache, home, left,
                      limit)
    original = cache.get(key, {})
    if any(r[3] for r in original.values()) or len(original) < len(groups):
        out["timeout"] = True
        return out
    if not groups and own_runner is None and not added_groups:
        out["note"] = ("no test of the repository touches the changed files"
                       if not tests else
                       "no test command of this repository takes the test "
                       "files that touch the changed files")
        if own_path:
            say(f"  after turn {t}: own test: no test command of this "
                "repository takes a file at its path")
        return out

    # the patched code: the repository's tests, then the own test by itself
    # (in the user's own repository the working folder holds the changes
    # and the own test already: nothing is applied)
    env = place.open(min(limit, left()), changed=True) if place \
        else container(task, min(limit, left()))
    now, own, added_runs = {}, None, {}
    try:
        if place:
            applied = (0, "(the working folder holds the changes)", 0, False)
        else:
            env.write_file("/tmp/replay.patch", patch_text)
            applied = run_command(env, APPLY)
        for i, files in groups.items():
            now[i] = run_command(env, with_files(runners[i]["command"], files))
            if now[i][3] or left() <= 0:
                break
        stopped = any(r[3] for r in now.values()) or len(now) < len(groups)
        if own_runner is not None and not stopped and left() > 0:
            own = run_command(env, with_files(runners[own_runner]["command"],
                                              [own_path]))
        for i, files in added_groups.items():
            if stopped or (own and own[3]) or left() <= 0:
                break
            added_runs[i] = run_command(
                env, with_files(runners[i]["command"], files))
            stopped = added_runs[i][3]
    finally:
        env.cleanup()
    run.write(os.path.join(home, f"tests_after_turn{t}.log"),
              f"### the patch: exit {applied[0]}\n{applied[1]}\n\n"
              + "\n\n".join(f"### {runners[i]['what']}: exit {r[0]} ({r[2]}s)\n{r[1]}"
                            for i, r in now.items())
              + (f"\n\n### own test {own_path}: exit {own[0]} ({own[2]}s)\n{own[1]}"
                 if own else "")
              + "".join(f"\n\n### added tests {' '.join(added_groups[i])}: "
                        f"exit {r[0]} ({r[2]}s)\n{r[1]}"
                        for i, r in added_runs.items()))
    if stopped or (own and own[3]):
        out["timeout"] = True
        return out
    if place and place.blocked > blocked_before:
        # the guard refused a test command: there is no test result to read
        out["note"] = ("the guard of this machine blocked a test command: "
                       "the tests were not run")
        say(f"  after turn {t}: {out['note']}")
        return out

    details = []
    for i, files in groups.items():
        (e0, o0, s0, _), (e1, o1, s1, _) = original[i], now[i]
        record = {"runner": runners[i]["what"], "files": len(files),
                  "original_exit": e0, "original_secs": s0,
                  "now_exit": e1, "now_secs": s1, "new_failures": 0}
        if e1 != 0:
            names, text, how, uses = read_both(
                args, os.path.join(home, f"reader_turn{t}_runner{i + 1}"),
                runners[i]["what"], e0, o0, e1, o1, left)
            reader_used(uses)
            record.update(new_failures=len(names), read=how)
            out["broke"] += names
            if text:
                details.append(text)
        out["runs"].append(record)
        say(f"  after turn {t}: tests {len(files)} file(s), {runners[i]['what']}"
            f" | original: exit {e0} ({s0}s) | now: exit {e1} ({s1}s) | "
            f"new failures: {record['new_failures']}"
            + (f" (read: {record['read']})" if e1 != 0 else ""))
    out["details"] = "\n\n".join(details)
    if groups and not out["broke"]:
        out["note"] = "the changes broke none of the tests"
    elif not groups:
        out["note"] = "no test of the repository touches the changed files"

    if own_path and own is None:
        say(f"  after turn {t}: own test: no test command of this repository "
            "takes a file at its path")
    elif own:
        out["own_seen"] = True
        if own[0] != 0:
            names, text, could_run, how, uses = read_own(
                args, os.path.join(home, f"reader_turn{t}_own"), own_path,
                own[0], own[1], left)
            reader_used(uses)
            out.update(own_failed=names, own_details=text,
                       own_broken=not could_run)
        say(f"  after turn {t}: own test: "
            + ("passes" if own[0] == 0 else
               "could not be loaded" if out["own_broken"] else
               f"{len(out['own_failed'])} failure(s)")
            + f" (exit {own[0]}, {own[2]}s)"
            + (f" (read: {how})" if own[0] != 0 else ""))
    for i, (e1, o1, s1, _) in added_runs.items():
        files = " ".join(added_groups[i])
        if e1 != 0:
            names, text, _, how, uses = read_own(
                args, os.path.join(home, f"reader_turn{t}_added{i + 1}"),
                files, e1, o1, left)
            reader_used(uses)
            out["added_failed"] += names
            out["added_details"] = "\n\n".join(
                x for x in (out["added_details"], text) if x)
        say(f"  after turn {t}: added tests ({files}): "
            + ("pass" if e1 == 0 else f"fail (read: {how})")
            + f" (exit {e1}, {s1}s)")
    if out["reader"]["calls"]:
        say(f"  after turn {t}: test reader: {out['reader']['calls']} call(s), "
            f"cost ${out['reader']['cost']:.4f}")
    return out


# ── test discovery, in turns ──────────────────────────────────────────────────
# In turns. Each turn is one new message to the cheap model: the job, what
# is known about the repository, the files and command outputs it asked
# for, its last result and what the check said about it. After a turn that
# gives a result, the result is checked with no model involved; when the
# check passes, it is saved for the repository.
#
# There is no limit on the number of turns. Discovery ends when a result is
# accepted, when the task's time is up, or when a call of the model fails.

DISCOVERY_SYSTEM = ("You find out how the tests of a software repository are "
                    "run. You answer with one JSON object only, with no "
                    "other text.")

DISCOVERY_QUESTION = (
    "How are the tests of this repository run? Show the settings of the test "
    "runner, the test commands or scripts in the project's build and package "
    "files, the steps of the continuous integration that run the tests, and "
    "two short existing test files.")

DISCOVERY_JOB = """## The job

Find out how the tests of this repository are run. Nothing is fixed and no \
file of the repository is changed.

The repository may have more than one kind of test (for example Python \
tests and JavaScript tests, each with its own runner). Handle each kind \
that can run on the machine described below. Leave out a kind that cannot \
(for example tests that need a browser, the network, or a service that is \
not installed).

{machine}

For each kind of test, give:

1. The command: one bash command that runs chosen test files. Write the \
text {{files}} in it where the paths of the test files go; the paths are put \
there separated by spaces. When you are not sure which way works on this \
machine, give several commands for the same kind of test: ways that really \
differ (another tool, another option, another setting), not small variants \
of one way. Each is tried on its own, and the first that passes the check \
is used. With each command, say how many seconds one run of it may take on \
one small test file: a run that takes longer is stopped and counts as \
failed. A command must:
   - do by itself everything it needs (start a service, write a settings \
file, set a variable): it is run on a fresh copy of the machine each time;
   - exit with 0 when every chosen test passes, and with another number \
when a test fails;
   - print the name of each test that fails and its error;
   - not install anything from the network.
2. Two new test files, with their whole text: one with a single test that \
passes, and one with a single test that fails (for example a check that 1 \
equals 2). Put them where the repository keeps its tests of this kind and \
name them the way those tests are named, so that the runner finds them. \
They must not be files that exist already.
3. One test file that is already in the repository and passes with the \
command.

The "matches" of a command says which test files the command is for: a \
test file that no "matches" takes is not run. You do not have to go through \
the test files one by one. If you know of test files that cannot run on this \
machine, you may name them in "cannot_run" with the reason.

Your result is checked on a fresh copy of the machine: each command is run \
on the passing file, on the failing file, on both together, and on the \
example file.

## The repository

Files in its root folder:

{root}

Its folders, two levels deep, with the number of files under each:

{tree}

## Pieces of the repository, gathered for this job

{evidence}
"""

DISCOVERY_ANSWER = """## What to answer

One JSON object. It may hold any of these three parts:

{{
  "need_files": ["path of a file of the repository that you want to read"],
  "run": [
    {{"command": "a bash command that you want run on the machine, to see what it prints", "seconds": "a number: the command is stopped when it runs longer"}}
  ],
  "runners": [
    {{
      "what": "a few words: which tests, which runner",
      "commands": [
        {{"command": "a command, with {{files}} in it", "seconds": "a number: the most one run of it may take on one of the three files below"}}
      ],
      "matches": "a regular expression: the paths (from the root folder) of the test files that this command is for",
      "new_test_rule": "one or two sentences: where a new test file of this kind goes, and how it must be named",
      "passing_test": {{"path": "the path of the new test file that passes", "text": "its whole text"}},
      "failing_test": {{"path": "the path of the new test file that fails", "text": "its whole text"}},
      "example_test": "the path of a test file of the repository that passes"
    }}
  ],
  "cannot_run": [
    {{"matches": "a regular expression: test files of the repository that cannot run on this machine", "why": "a few words"}}
  ]
}}

What you ask for with "need_files" and "run" is in the next message; ask \
for commands that print little. Give "runners" as soon as you can: when it \
passes the check, the job is done."""

# the machine of a benchmark task (for the user's own repository the place
# describes the machine: rp_agent/frame/local.py)
MACHINE = ("The machine: a Linux container that holds the repository with "
           "everything it needs already installed. It has no network. "
           "Commands run with bash from the root folder of the repository.")

TIME_UP = "the task's time was up"
GIVEN_FAILS = ("the test command that was given does not pass its check "
               "(twice with the same result)")
GIVEN_UNUSABLE = "the test command that was given cannot be used: "
GAVE_UP = "the test model found no command that ends cleanly: "

# added to the job when a command that was accepted does not end with 0 on
# test files of the task, though no test fails in them (clean_end())
FIX_JOB = """
## A command that was accepted does not end cleanly on this machine

The result under "Your last result" was accepted for this repository. Then \
its command was run on test files of the repository, on the unchanged code. \
A reader of what the run printed found no failed test in it, and still the \
command did not exit with 0. A command must exit with 0 when every chosen \
test passes.

{entries}

Give the result again, with a command for these test files that exits with \
0 on them. What else is in the result may stay as it is. Your result gets a \
fifth check: the command is run on these test files and must exit with 0. \
These test files ran on this machine: a "matches" must take them, and \
"cannot_run" must not name them.

If you find that no command can exit with 0 on them on this machine, answer \
with {{"give_up": "the reason"}} and nothing else: the command that was \
accepted then stays in use.
"""
FIX_ENTRY = """command: {command}
test files: {files}
exit code: {exit}

What the run printed:

{output}
"""

# added to the job when the user gave the test command (--test-command)
GIVEN_JOB = """
## The test command is given

The user of this repository gave the test command and the pattern of its \
test files. Use them exactly as they are, as the only entry of "runners": \
do not look for another command and do not change them. Your job is the \
rest of that entry: "what", "new_test_rule", the two new test files, the \
example file, and the seconds one run may take.

command: {command}
matches: {matches}
"""


def given_command(args):
    """The test command the user gave, as {"command", "matches"}; None when
    the command is to be found."""
    command = (getattr(args, "test_command", "") or "").strip()
    return {"command": command,
            "matches": (getattr(args, "test_matches", "") or "").strip()} \
        if command else None

RUNNER_FIELDS = ("what", "command", "matches", "new_test_rule", "example_test")
# what the model must give as text for each runner (its commands come apart)
ASKED_FIELDS = ("what", "matches", "new_test_rule", "example_test")


def repo_layout(repo):
    """(the files of the root folder, the folders two levels deep with the
    number of tracked files under each), as text."""
    names = [n for n in run.sh(["git", "-C", repo, "-c", "core.quotepath=false",
                                "ls-files"]).stdout.splitlines() if n]
    root = sorted(n for n in names if "/" not in n)
    counts = {}
    for n in names:
        parts = n.split("/")[:-1]
        for depth in (1, 2):
            if len(parts) >= depth:
                key = "/".join(parts[:depth]) + "/"
                counts[key] = counts.get(key, 0) + 1
    return ("\n".join(root) or "(none)",
            "\n".join(f"{k}  ({counts[k]})" for k in sorted(counts)) or "(none)")


def read_cannot(got):
    """(the "cannot_run" entries with their compiled rule, problem)."""
    out = []
    for i, c in enumerate(got.get("cannot_run") or [], 1):
        if not (isinstance(c, dict) and isinstance(c.get("matches"), str)
                and c["matches"].strip()):
            return None, f'Entry {i} of "cannot_run" has no text in "matches".'
        try:
            out.append({"matches": c["matches"], "why": str(c.get("why") or ""),
                        "rule": re.compile(c["matches"])})
        except re.error as e:
            return None, (f'Entry {i} of "cannot_run": "matches" is not a '
                          f"valid regular expression: {e}")
    return out, None


def not_taken(rules, cannot, tests_all):
    """The test files of the repository that no command takes and that
    "cannot_run" does not name, among the kinds (file endings) that the
    commands do take. `rules`: the compiled "matches" of the runners."""
    ending = lambda f: os.path.splitext(f)[1]
    kinds = {ending(f) for f in tests_all if any(r.search(f) for r in rules)}
    return [f for f in tests_all
            if ending(f) in kinds and not any(r.search(f) for r in rules)
            and not any(c["rule"].search(f) for c in cannot)]


def a_time(value):
    """Is this a number of seconds greater than 0?"""
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and value == value and 0 < value < float("inf"))


def read_proposal(got, repo):
    """(runners, problem) from the model's JSON: the form of "runners"
    checked, with no model involved. A runner comes back with the paths in
    "passing_test" and "failing_test" and the two texts in "texts"."""
    runners = got.get("runners")
    if not isinstance(runners, list) or not runners:
        return None, 'There is no list "runners" with at least one entry.'
    out = []
    for i, r in enumerate(runners, 1):
        if not isinstance(r, dict):
            return None, f'Entry {i} of "runners" is not an object.'
        for f in ASKED_FIELDS:
            if not isinstance(r.get(f), str) or not r[f].strip():
                return None, f'Entry {i} of "runners" has no text in "{f}".'
        # the commands of this kind of test, each with its time
        asked = r.get("commands")
        if asked is None and "command" in r:
            asked = [{"command": r.get("command"), "seconds": r.get("seconds")}]
        if not isinstance(asked, list) or not asked:
            return None, (f'Entry {i} of "runners" has no list "commands" with '
                          "at least one command.")
        ways = []
        for k, w in enumerate(asked, 1):
            if not (isinstance(w, dict) and isinstance(w.get("command"), str)
                    and w["command"].strip()):
                return None, (f'Entry {i}, command {k}: there is no text in '
                              '"command".')
            if "{files}" not in w["command"]:
                return None, (f"Entry {i}, command {k}: the command does not "
                              "contain the text {files}.")
            if not a_time(w.get("seconds")):
                return None, (f'Entry {i}, command {k}: "seconds" must be a '
                              "number greater than 0: the most one run of "
                              "the command may take.")
            if all(w["command"] != x["command"] for x in ways):
                ways.append({"command": w["command"],
                             "seconds": float(w["seconds"])})
        try:
            rule = re.compile(r["matches"])
        except re.error as e:
            return None, (f'Entry {i}: "matches" is not a valid regular '
                          f"expression: {e}")
        clean = lambda p: re.sub(r"^(\./)+", "", str(p).strip())
        new = dict(r, example_test=clean(r["example_test"]), texts={},
                   ways=ways, command=ways[0]["command"],
                   seconds=ways[0]["seconds"])
        new.pop("commands", None)
        for f in ("passing_test", "failing_test"):
            t = r.get(f)
            if not (isinstance(t, dict) and isinstance(t.get("path"), str)
                    and t["path"].strip() and isinstance(t.get("text"), str)
                    and t["text"].strip()):
                return None, (f'Entry {i}: "{f}" must have a "path" and the '
                              'whole "text" of the file.')
            new[f] = clean(t["path"])
            text = t["text"] if t["text"].endswith("\n") else t["text"] + "\n"
            new["texts"][new[f]] = text
            if os.path.exists(os.path.join(repo, new[f])):
                return None, (f"Entry {i}: {new[f]} is a file of the "
                              "repository already. The two test files must "
                              "be new files.")
        paths = [new["passing_test"], new["failing_test"], new["example_test"]]
        if len(set(paths)) < 3:
            return None, (f"Entry {i}: the passing file, the failing file and "
                          "the example file must be three different files.")
        for f, p in zip(("passing_test", "failing_test", "example_test"), paths):
            if not rule.search(p):
                return None, (f'Entry {i}: "matches" does not match the path '
                              f'in "{f}" ({p}).')
        if not os.path.isfile(os.path.join(repo, new["example_test"])):
            return None, (f'Entry {i}: "example_test" ({new["example_test"]}) '
                          "is not a file of the repository.")
        out.append(new)
    return out, None


def saved_form(runners, checks):
    """The runners as they are saved in test_setup.json."""
    return [dict({k: r[k] for k in RUNNER_FIELDS},
                 **({"seconds": r["seconds"]} if r.get("seconds") else {}),
                 passing_test={"path": r["passing_test"],
                               "text": r["texts"][r["passing_test"]]},
                 failing_test={"path": r["failing_test"],
                               "text": r["texts"][r["failing_test"]]},
                 checks=c)
            for r, c in zip(runners, checks)]


def how_ended(recs, bad, seconds):
    """One line: how the check of one command ended."""
    for n, c in enumerate(recs, 1):
        if not c["ok"]:
            return (f"check {n} ({c['check']}): "
                    + ((f"stopped, it ran longer than the {seconds:g} "
                        "seconds given for it" if seconds
                        else "stopped, it ran too long") if c["stopped"]
                       else f"exit {c['returncode']}, expected {c['expected']}"))
    return "passed its checks" if not bad else bad[0].split("\n")[0][:300]


def checked(task, runners, limit, base, say, place=None, tried=None, turn=0,
            bad_of=None):
    """The four checks of every runner, for each of its commands ("ways"; a
    saved runner has one), each on a fresh container of the task's image:
    the commands of a runner are checked at the same time, the first that
    passes is the runner's command, and the others are stopped. With `place`
    (the user's own repository, as it was before the change) there is one
    folder, so the commands are checked one after the other, until one
    passes. One run of a command may take the seconds given with it (and
    never more than `limit`).
    Returns (records per runner, problems). `tried`: a list that gets one
    entry for each command checked. `bad_of`: a list that gets, for each
    runner, its own problems ([] when it holds)."""
    from rp_agent.discovery import check_runner
    records, problems = [], []
    for i, r in enumerate(runners, 1):
        ways = r.get("ways") or [{"command": r["command"],
                                  "seconds": r.get("seconds")}]
        say(f"    runner {i}: {r['what']}"
            + (f" ({len(ways)} commands)" if len(ways) > 1 else ""))
        time_of = lambda w: min(limit, w["seconds"]) if w["seconds"] else limit
        log_of = lambda k: (f"{base}_runner{i}" if len(ways) == 1
                            else f"{base}_runner{i}_command{k + 1}")
        got, envs, guard, won = {}, {}, threading.Lock(), threading.Event()

        def one(k):
            """The four checks of command k: (records, problems, lines)."""
            lines = []

            def make():
                env = container(task, time_of(ways[k]), place)
                with guard:
                    envs[k] = env
                    late = won.is_set()
                if late:                     # another command passed meanwhile
                    env.cleanup()
                return env
            try:
                recs, bad = check_runner(dict(r, command=ways[k]["command"]),
                                         r["texts"], make, log_of(k), lines.append)
            except Exception as e:
                if not won.is_set():
                    raise
                recs, bad = [], [f"stopped ({e})"]
            return recs, bad, lines

        def taken(k, recs, bad, lines, stopped=False):
            got[k] = (recs, bad)
            for line in lines if len(ways) == 1 else (
                    [f"    command {k + 1}: {ways[k]['command'][:110]}"]
                    + ([] if not stopped else
                       ["      stopped: another command passed first"])
                    + ([] if stopped else lines)):
                say(line)

        winner = None
        if place or len(ways) == 1:
            for k in range(len(ways)):
                taken(k, *one(k))
                if not got[k][1]:
                    winner = k
                    break
        else:
            with concurrent.futures.ThreadPoolExecutor(len(ways)) as pool:
                jobs = {pool.submit(one, k): k for k in range(len(ways))}
                for job in concurrent.futures.as_completed(jobs):
                    k = jobs[job]
                    recs, bad, lines = job.result()
                    if winner is not None:
                        taken(k, [], ["stopped"], [], stopped=True)
                        continue
                    taken(k, recs, bad, lines)
                    if not bad:
                        winner = k
                        with guard:
                            won.set()
                            for kk, env in envs.items():
                                if kk != k:
                                    env.cleanup()
        for k, w in enumerate(ways):
            if tried is not None and k in got:
                stopped = winner is not None and k != winner and got[k][1] == ["stopped"]
                new = {"turn": turn, "what": r["what"], "command": w["command"],
                       "seconds": w["seconds"],
                       "ended": ("stopped: another command passed first" if stopped
                                 else how_ended(*got[k], w["seconds"] or 0))}
                same = lambda x: all(x[f] == new[f] for f in ("what", "command", "ended"))
                if not any(same(x) for x in tried):   # listed once, however often it is given
                    tried.append(new)
        if winner is not None:
            r["command"], r["seconds"] = ways[winner]["command"], ways[winner]["seconds"]
            if len(ways) > 1:
                say(f"    command {winner + 1} is taken")
            records.append(got[winner][0])
            if bad_of is not None:
                bad_of.append([])
            continue
        records.append(got[0][0])
        mine = []
        for k, w in enumerate(ways):
            name = (f"Entry {i} ({r['what']})" if len(ways) == 1 else
                    f"Entry {i} ({r['what']}), command {k + 1} ({w['command']})")
            mine += [f"{name}: {b}" for b in got[k][1]]
        problems += mine
        if bad_of is not None:
            bad_of.append(mine)
    return records, problems


def answer_form(runners, cannot):
    """Accepted runners as the model would answer them."""
    return {"runners": [
        {"what": r["what"],
         "commands": [{"command": r["command"], "seconds": r.get("seconds")}],
         "matches": r["matches"], "new_test_rule": r["new_test_rule"],
         "passing_test": r["passing_test"], "failing_test": r["failing_test"],
         "example_test": r["example_test"]} for r in runners],
        "cannot_run": [{"matches": c["matches"], "why": c["why"]}
                       for c in cannot]}


def place_fix_files(fix, runners, cannot):
    """Puts the test files of `fix` on the runners that take them ("also":
    the fifth check). Returns a problem, or ""."""
    for r in runners:
        r.pop("also", None)
    for u in fix["entries"]:
        for f in u["files"]:
            if any(c["rule"].search(f) for c in cannot):
                return (f'{f} is named in "cannot_run". It ran on this '
                        "machine, and no test failed in it: a \"matches\" "
                        "must take it.")
            r = next((r for r in runners if re.search(r["matches"], f)), None)
            if r is None:
                return (f'No "matches" takes {f}. It ran on this machine, '
                        "and no test failed in it: a command must take it "
                        "and exit with 0 on it.")
            r.setdefault("also", []).append(f)
    return ""


def discover(args, task, repo, out_dir, gather, left, limit, say, is_test,
             before=None, fix=None):
    """Test discovery for the repository of `task`, in turns.
    `repo`: the copy of the repository on this machine. `gather(question)`:
    the evidence engine. `is_test(path)`: the frame's rule for what a test
    file is. `before`: the "state" of a discovery of this repository that
    was not accepted (another task ran out of time): this one goes on from
    there. `fix`: runners that were accepted, and the test files on which
    their command did not end with 0 though no test failed (clean_end()):
    the discovery goes on from those runners, and a result is accepted only
    when its command exits with 0 on these files too.
    Returns the record; it holds "accepted" and, when accepted,
    "runners" in the saved form and "cannot_run"; when not accepted, "state"
    for the task that goes on."""
    os.makedirs(out_dir, exist_ok=True)
    t0 = time.time()
    place = getattr(args, "place", None)
    record = {"task": task, "model": args.test_model, "accepted": False,
              "runners": [], "turns": [], "model_calls": 0, "cost": 0.0}
    given = given_command(args)
    if given:
        record["given"] = given
    res = gather(DISCOVERY_QUESTION)
    info = res.get("info") or {}
    record["evidence"] = {
        "pieces": len(res.get("evidence") or []), "secs": res.get("secs"),
        "cost": sum((info.get(k) or {}).get("cost") or 0
                    for k in ("select", "expand"))}
    record["cost"] += record["evidence"]["cost"]
    ev_text, _ = run.evidence_text(repo, res)
    root, tree = repo_layout(repo)
    tests_all = [f for f in run.sh(
        ["git", "-C", repo, "-c", "core.quotepath=false", "ls-files"]
    ).stdout.splitlines() if f and is_test(f)]
    job = DISCOVERY_JOB.format(root=root, tree=tree,
                               machine=place.machine if place else MACHINE,
                               evidence=ev_text or "(nothing was gathered)")
    unusable = ""
    if given:
        job += GIVEN_JOB.format(**given)
        # a given command that can never be accepted: said at once, with no
        # call of the model
        if "{files}" not in given["command"]:
            unusable = "it does not contain the text {files}"
        elif not given["matches"]:
            unusable = "no pattern of its test files was given with it"
        else:
            try:
                re.compile(given["matches"])
            except re.error as e:
                unusable = ("the pattern of its test files is not a valid "
                            f"regular expression ({e})")
        if unusable:
            record["ended"] = GIVEN_UNUSABLE + unusable
    if fix:
        job += FIX_JOB.format(entries="\n".join(
            FIX_ENTRY.format(command=u["command"], files=" ".join(u["files"]),
                             exit=u["exit"], output=u["output"])
            for u in fix["entries"]))
    say(f"  test discovery: {record['evidence']['pieces']} piece(s) gathered "
        f"({record['evidence']['secs']}s)"
        + (" | the test command is given" if given else ""))
    files, outputs, last, tried = {}, [], "", []
    last_form = None              # the last problem of form (a given command)
    n = 0
    if before:
        # what the earlier task read, ran and tried: not done again
        for p in before.get("files") or []:
            full = os.path.realpath(os.path.join(repo, p))
            inside = full.startswith(os.path.realpath(repo) + os.sep)
            files[p] = (run.read(full) if inside and os.path.isfile(full)
                        else "(There is no such file in the repository.)")
        outputs = [tuple(x) for x in before.get("outputs") or []]
        tried = list(before.get("tried") or [])
        last = before.get("last") or ""
        n = int(before.get("turn") or 0)
        record["continued"] = {"from_task": before.get("task"), "from_turn": n}
        say(f"  test discovery: goes on after turn {n} of an earlier task "
            f"({len(tried)} command(s) tried there)")
    if fix and not last:
        last = (json.dumps(answer_form(fix["runners"], fix["cannot"]), indent=1)
                + "\n\nIt was accepted before. It is not accepted any more: "
                "see \"A command that was accepted does not end cleanly on "
                "this machine\" above.")
    while not unusable and left() > 0:
        n += 1
        message = job
        if before:
            message += (
                "\n(An earlier task worked on this job, on another commit of "
                "the same repository, and ran out of time. What it read, ran "
                "and tried is below with your own.)\n")
        if tried:
            message += (
                "\n## The test commands checked so far, and how each ended\n\n"
                + "\n".join(f"- turn {x['turn']}, {x['what']}: `{x['command']}` "
                            f"→ {x['ended']}" for x in tried)
                + "\n\nA command of this list was checked already: giving it "
                "again gives the same result.\n")
        if files:
            message += "\n## The files you asked for\n\n" + "\n\n".join(
                f"### {p}\n\n{t}" for p, t in files.items()) + "\n"
        if outputs:
            message += "\n## The commands you asked for\n\n" + "\n\n".join(
                f"$ {c}\nexit code: {e}\n{o}" for c, e, o in outputs) + "\n"
        if last:
            message += "\n## Your last result, and what its check said\n\n" + last + "\n"
        message += "\n" + DISCOVERY_ANSWER.format()
        got, use = ask_reader(args, os.path.join(out_dir, f"discovery_turn{n}"),
                              message, DISCOVERY_SYSTEM, left)
        record["model_calls"] += 1
        record["cost"] += use.get("cost") or 0
        turn = {"turn": n, "model": use, "chars": len(message)}
        record["turns"].append(turn)
        say(f"  test discovery, turn {n}: {len(message):,} characters, "
            f"cost ${use.get('cost') or 0:.4f} ({use.get('secs')}s)")
        if use.get("error"):
            # the call itself failed (not its answer), and sending it again
            # could not help or the time ran out meanwhile
            record["ended"] = "a call of the model failed: " + use["error"]
            say("    the call of the model failed: " + use["error"][:200])
            break
        if got is None:
            last = "(Your last answer was not one readable JSON object.)"
            turn["problem"] = "the answer was not readable JSON"
            say("    the answer was not readable JSON")
            continue
        if fix and "runners" not in got and isinstance(got.get("give_up"), str) \
                and got["give_up"].strip():
            record["ended"] = GAVE_UP + got["give_up"].strip()
            turn["gave_up"] = True
            say("    " + record["ended"][:300])
            break
        if "runners" in got:
            if given and isinstance(got["runners"], list) and got["runners"] \
                    and isinstance(got["runners"][0], dict):
                # the command and the pattern are the user's, whatever the
                # model wrote in their place
                r = got["runners"][0]
                asked = r.get("commands")
                seconds = (asked[0].get("seconds") if isinstance(asked, list)
                           and asked and isinstance(asked[0], dict)
                           else r.get("seconds"))
                r.pop("command", None)
                r.update(commands=[{"command": given["command"],
                                    "seconds": seconds}],
                         matches=given["matches"])
                got["runners"] = [r]
            before_check = len(tried)
            runners, problem = read_proposal(got, repo)
            cannot, problem2 = read_cannot(got)
            problems = [p for p in (problem, problem2) if p]
            checks = []
            if fix and runners and cannot is not None:
                problem3 = place_fix_files(fix, runners, cannot)
                if problem3:
                    problems.append(problem3)
            if runners and cannot is not None and not problems:
                checks, problems = checked(
                    task, runners, min(limit, max(1, left())),
                    os.path.join(out_dir, f"discovery_turn{n}"), say, place,
                    tried, n)
            turn.update(runners=len(runners or []), problems=problems)
            if runners and cannot is not None and not problems:
                # Accepted: every command passed its four checks. Which test
                # files the commands take is counted for the record only; a
                # test file that no command takes is not run, and the frame
                # says so when a task's change touches one (check()).
                rules = [re.compile(r["matches"]) for r in runners]
                taken = [f for f in tests_all if any(r.search(f) for r in rules)]
                named = [f for f in tests_all
                         if f not in taken and any(c["rule"].search(f) for c in cannot)]
                loose = not_taken(rules, cannot, tests_all)
                record.update(
                    accepted=True, runners=saved_form(runners, checks),
                    cannot_run=[{"matches": c["matches"], "why": c["why"]}
                                for c in cannot],
                    test_files={"taken_by_a_command": len(taken),
                                "named_cannot_run": len(named),
                                "taken_by_no_command": len(loose)})
                say(f"  test discovery: ACCEPTED in turn {n}")
                for r in runners:
                    say(f"    {r['what']}: {r['command']}")
                say(f"    test files of the repository: {len(taken)} taken by "
                    f"a command, {len(named)} named as not runnable here, "
                    f"{len(loose)} of the same kinds taken by no command "
                    "(not run)")
                for c in cannot:
                    say(f"      cannot run: {c['matches']}  ({c['why']})")
                break
            say(f"    not accepted: {len(problems)} problem(s)")
            if given and checks and len(tried) == before_check:
                # the same command gave the same result as before: other
                # test files do not change it, so going on cannot help
                record["ended"] = GIVEN_FAILS
                say("    " + GIVEN_FAILS + ":")
                for x in tried:
                    if x["command"] == given["command"]:
                        say(f"      {x['ended']}")
                break
            if given and not checks:
                # nothing was run: the entry itself was not usable. The same
                # problem twice in a row: going on cannot help either
                if problems == last_form:
                    record["ended"] = GIVEN_UNUSABLE + problems[0][:400]
                    say("    " + record["ended"])
                    break
                last_form = problems
            else:
                last_form = None
            last = (json.dumps({"runners": got["runners"]}, indent=1)
                    + "\n\nIt is not accepted yet:\n\n" + "\n\n".join(problems))
        # what it asked to see, for the next message
        for p in [x for x in (got.get("need_files") or []) if isinstance(x, str)]:
            p = re.sub(r"^(\./)+", "", p.strip())
            full = os.path.realpath(os.path.join(repo, p))
            inside = full.startswith(os.path.realpath(repo) + os.sep)
            files[p] = (run.read(full) if inside and os.path.isfile(full)
                        else "(There is no such file in the repository.)")
        commands = []                 # (the command, the seconds it may run)
        for c in got.get("run") or []:
            text = c.get("command") if isinstance(c, dict) else c
            if not isinstance(text, str) or not text.strip():
                continue
            if isinstance(c, dict) and a_time(c.get("seconds")):
                commands.append((text, float(c["seconds"])))
            else:
                outputs.append((text, "(not run)", (
                    'It was not run: each entry of "run" is an object with '
                    '"command" and "seconds" (a number greater than 0: the '
                    "command is stopped when it runs longer).")))
        if commands and left() > 0:
            env = container(task, min(limit, max(1, left())), place)
            try:
                for c, seconds in commands:
                    e, o, secs, stopped = run_command(
                        env, c, min(seconds, max(1, left())))
                    if stopped:
                        o += (f"\n(It was stopped after {secs}s: it ran longer "
                              f"than the {seconds:g} seconds given for it.)")
                    outputs.append((c, e, o))
                    say(f"    ran: {c[:100]}{' …' if len(c) > 100 else ''}"
                        f"  → exit {e} ({secs}s)"
                        + (" STOPPED at its time" if stopped else ""))
            finally:
                env.cleanup()
        turn.update(asked_files=len(got.get("need_files") or []),
                    asked_commands=len(commands))
    if not record["accepted"]:
        record.setdefault("ended", TIME_UP)
        # for the next task of the repository, which goes on from here
        record["state"] = {"task": task, "turn": n, "files": list(files),
                           "outputs": [list(x) for x in outputs],
                           "tried": tried, "last": last}
        say(f"  test discovery: NOT accepted ({record['ended']}): "
            + ("the command that was accepted before stays in use" if fix
               else "no test is run for this task"))
        if not place and not fix:
            # said at once too: a task's own lines are printed when it ends
            print(f"  [{time.strftime('%H:%M:%S')}] test discovery was NOT "
                  f"accepted in {task} ({record['ended']}, after turn {n}). "
                  "This task runs with no tests of the repository.",
                  flush=True)
    record["secs"] = round(time.time() - t0, 1)
    record["cost"] = round(record["cost"], 6)
    run.write(os.path.join(out_dir, "discovery.json"), json.dumps(record, indent=1))
    return record


# one discovery for a repository at a time: the tasks of the same repository
# that run next to it wait for its result
_LOCKS, _LOCKS_GUARD = {}, threading.Lock()


def runners_for_task(args, task, home, repo, gather, clock, left, limit, say,
                     is_test):
    """The test commands to use for this task, and the record of how they
    were got. The repository's saved commands are checked on this task's own
    image (its code is another commit), each by itself: those that pass the
    four checks are used, and one that does not is left out for this task
    (the test files it takes are then not run here, and that is said). When
    none of them passes, discovery runs for this task.

    Discovery has no limit on its turns, so it can use up a task's time.
    When that happened (or a call of the model failed), the task runs with
    no tests, and what the discovery read, ran and tried is saved for the
    repository: the next task of the repository goes on from there, in its
    own time. Deleting the
    repository's test_setup.json makes the next task start from nothing."""
    place = getattr(args, "place", None)
    name = place.name if place else (repo_of(task) or task)
    folder = os.path.join(args.discovered, name)
    setup = os.path.join(folder, "test_setup.json")
    find = lambda before=None: discover(
        args, task, repo, os.path.join(home, "discovery"), gather, left,
        limit, say, is_test, before)
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(name, threading.Lock())
    waited = time.time()
    with lock:
        # the wait for another task's discovery is not this task's time
        clock["paused"] += time.time() - waited
        saved = run.load(setup) or {}
        if saved.get("given") != given_command(args):
            # saved for another test command than the one in use now (given
            # then and not now, or the other way round, or changed)
            saved = {}
        if not saved.get("accepted"):
            # nothing saved, or a discovery that ran out of time in another
            # task: this task goes on from what that one left
            rec = find(saved.get("state"))
            # accepted or not, it is saved: a discovery that was not
            # accepted (the time was up, or a call of the model failed) is
            # gone on with by the next task
            run.write(setup, json.dumps(rec, indent=1))
            return load_runners_from(rec), {
                "how": ("found for this repository" if not saved.get("state")
                        else "found for this repository, going on from an "
                             "earlier task"),
                **summary_of(rec)}
    if saved.get("task") == task:
        return load_runners_from(saved), {"how": "saved by this task before"}
    # another task of the repository found them: do they hold on this code?
    t0 = time.time()
    runners = load_runners_from(saved)
    plain = [dict(r, passing_test=r["passing_test"]["path"],
                  failing_test=r["failing_test"]["path"],
                  texts={r["passing_test"]["path"]: r["passing_test"]["text"],
                         r["failing_test"]["path"]: r["failing_test"]["text"]})
             for r in runners]
    say("  test discovery: the repository's saved test command is checked on "
        "this task's code")
    bad = []
    checked(task, plain, min(limit, max(1, left())),
            os.path.join(home, "saved_command"), say, place, bad_of=bad)
    held = [r for r, b in zip(runners, bad) if not b]
    if len(held) == len(runners):
        return runners, {"how": "saved for the repository, checked on this task",
                         "secs": round(time.time() - t0, 1)}
    if held:
        left_out = [{"what": r["what"], "why": b[0].split("\n")[0][:400]}
                    for r, b in zip(runners, bad) if b]
        for x in left_out:
            say(f"    left out for this task: {x['what']}. It does not hold on "
                "this task's code, so the test files it takes are not run here.")
            say(f"      why: {x['why']}")
        return held, {"how": "saved for the repository, checked on this task; "
                             "a part of it was left out",
                      "left_out": left_out, "secs": round(time.time() - t0, 1)}
    say("    no part of it holds here: discovery runs for this task")
    rec = find()
    return load_runners_from(rec), {"how": "found for this task (the saved "
                                           "command did not pass here)",
                                    **summary_of(rec)}


def clean_end(args, task, home, repo, runners, how, tests, cache, gather,
              clock, left, limit, say, is_test):
    """Before the test commands are used: do they end cleanly on this task's
    own test files? `tests`: the test files that touch the change. They are
    run on the original code (the run the check after turn 1 needs anyway;
    it is kept in `cache` for it). A run that ends with another exit code
    than 0, while the reader finds that the tests ran and none failed, says
    that the command does not end cleanly on this machine: it passed its
    four checks on other files. Test discovery then goes on for it
    (discover(fix=…)); what is accepted replaces the repository's saved
    command. When nothing is accepted, the command stays as it was.
    `how`: the record runners_for_task() gave with the runners.
    Returns (the runners to use, the record or None when there was nothing
    to do)."""
    place = getattr(args, "place", None)
    name = place.name if place else (repo_of(task) or task)
    setup = os.path.join(args.discovered, name, "test_setup.json")
    # commands found for this task only, or with a part left out, are not
    # the repository's saved ones: what is found here stays with this task
    local = lambda: (
        str((how or {}).get("how") or "").startswith("found for this task")
        or bool((how or {}).get("left_out")))
    rec = {"model_calls": 0, "cost": 0.0}
    key, adopted, tried = tuple(tests), False, False
    while left() > 0:
        groups = groups_of(runners, tests)
        if not groups:
            break
        if key not in cache:
            original_runs(args, task, runners, groups, key, cache, home, left,
                          limit)
        original = cache[key]
        if any(r[3] for r in original.values()) or len(original) < len(groups):
            break                 # stopped for its time: the check says so
        unclean = []
        for i, (e0, o0, _, _) in original.items():
            if e0 == 0:
                continue
            got, use = ask_reader(
                args, os.path.join(home, f"reader_original_runner{i + 1}"),
                READER_CLEAN.format(e0=e0, now=numbered(o0)), left=left)
            rec["model_calls"] += 1
            rec["cost"] += use.get("cost") or 0
            if got and got.get("ran") is True and got.get("failures") == []:
                unclean.append({"what": runners[i]["what"],
                                "command": runners[i]["command"],
                                "files": groups[i], "exit": e0, "output": o0})
        if not unclean:
            break
        rec["unclean"] = [{k: u[k] for k in ("what", "command", "files", "exit")}
                          for u in unclean]
        for u in unclean:
            say(f"  the test command does not end cleanly: {u['what']} ended "
                f"with exit {u['exit']} on {len(u['files'])} test file(s) of "
                "this task, on the original code, and no test failed in that "
                "run")
        rec["stays"] = True       # until a command that ends cleanly is taken
        if tried:
            break                 # what was accepted here is unclean too
        if given_command(args):
            rec["ended"] = "the test command is given: it stays as it is"
            say("    " + rec["ended"])
            break
        run.write(os.path.join(home, "tests_original_unclean.log"),
                  "\n\n".join(f"### {u['what']}: exit {u['exit']}\n{u['output']}"
                              for u in unclean))
        asked = [[u["command"], u["exit"]] for u in unclean]
        with _LOCKS_GUARD:
            lock = _LOCKS.setdefault(name, threading.Lock())
        waited, adopt = time.time(), False
        with lock:
            # the wait for another task's discovery is not this task's time
            clock["paused"] += time.time() - waited
            saved = run.load(setup) or {}
            theirs = {r["what"]: r["command"] for r in saved.get("runners") or []} \
                if saved.get("accepted") else {}
            old = saved.get("clean_end") or {}
            if not local() and not adopted and any(
                    theirs.get(r["what"], r["command"]) != r["command"]
                    for r in runners):
                adopt = True      # another task replaced the command meanwhile
            elif not local() and old.get("for") == asked \
                    and str(old.get("ended") or "").startswith(GAVE_UP):
                rec["ended"] = old["ended"]
                say("    an earlier task of the repository looked for a "
                    "command that ends cleanly and found none. The command "
                    "stays as it is.")
                say("      " + old["ended"][:300])
                break
            else:
                tried = True
                found = discover(
                    args, task, repo, os.path.join(home, "discovery_clean_end"),
                    gather, left, limit, say, is_test,
                    before=old.get("state") if not local() and old.get("for") == asked
                    else None,
                    fix={"entries": unclean, "runners": runners,
                         "cannot": runners[0]["cannot"]})
                rec["model_calls"] += found["model_calls"]
                rec["cost"] += found["cost"]
                rec.update(accepted=found["accepted"], turns=len(found["turns"]),
                           secs=found.get("secs"))
                if found["accepted"]:
                    if not local():
                        run.write(setup, json.dumps(found, indent=1))
                    runners = load_runners_from(found)
                    rec["commands"] = [r["command"] for r in runners]
                    rec["stays"] = False
                    cache.clear()  # the original code is run again, with them
                    continue
                rec["ended"] = found.get("ended")
                if not local() and saved.get("accepted"):
                    saved["clean_end"] = {"for": asked, "task": task,
                                          "ended": found.get("ended"),
                                          "state": found.get("state")}
                    run.write(setup, json.dumps(saved, indent=1))
                break
        if adopt:
            say("    another task of the repository replaced the test command "
                "meanwhile: the new one is taken")
            runners, how = runners_for_task(
                args, task, home, repo, gather, clock, left, limit, say, is_test)
            rec["model_calls"] += how.get("model_calls") or 0
            rec["cost"] += how.get("cost") or 0
            rec["adopted"] = True
            rec["stays"] = False
            adopted = True
            cache.clear()
    rec["cost"] = round(rec["cost"], 6)
    return runners, (rec if rec["model_calls"] else None)


def summary_of(rec):
    return {"accepted": rec["accepted"], "model_calls": rec["model_calls"],
            "cost": rec["cost"], "secs": rec.get("secs"),
            "turns": len(rec["turns"]),
            **({"ended": rec["ended"]} if rec.get("ended") else {})}


def load_runners_from(rec):
    """The accepted runners of a discovery record, ready for use."""
    out, cannot = [], []
    for c in rec.get("cannot_run") or []:
        try:
            cannot.append(dict(c, rule=re.compile(c["matches"])))
        except (re.error, KeyError):
            continue
    for r in (rec.get("runners") or []) if rec.get("accepted") else []:
        try:
            # every runner carries the repository's "cannot_run" entries
            out.append(dict(r, rule=re.compile(r["matches"]), cannot=cannot))
        except (re.error, KeyError):
            continue
    return out
