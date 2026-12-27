"""The frame on the user's own repository, on this machine, without Docker.

The frame is the one the benchmark runs: evidence from the engine, three
writer turns at most, the fixed checks between them (test_check_run.py).
What differs is where the code is. A benchmark task has a copy of the
repository and a container for everything that runs. Here there is one
folder, the user's own, and everything happens in it:

- The edits are written into the user's files. Before the frame first writes
  to a file, the file is kept as it was (in memory and in the change's
  record folder). The changes are always compared with that, not with the
  last commit, so work the user has not committed is neither lost nor
  counted as the frame's.
- The tests run in the user's folder, where the project is installed. To
  run them on the code as it was before the change, the files the frame
  wrote are put back for the length of the run and then brought forward
  again. Only those files are moved. If one of them was changed by someone
  else meanwhile, it is left alone and the frame's version is saved beside
  the record.
- Every command the test model asks for is shown to rogue-protector's guard
  first. A command that is not allowed is not run. The compile check is the
  frame's own fixed code and is not asked about.
- git is used to read and to make the diff. The user's index, commits and
  branches are never touched.
- The frame sets no time limit here; the user stops a run with Ctrl-C. In
  test discovery a command runs for the seconds the test model gave for it.
"""

import hashlib
import json
import os
import platform
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

from rp_agent.frame import swebench_pro_run as run

HOME = os.path.join(os.path.expanduser("~"), ".rogue-protector")
CHANGES = os.path.join(HOME, "changes")   # the record of every change
TESTS = os.path.join(HOME, "tests")       # the test command found for a repository
WRITER = "anthropic/claude-opus-5.5"      # the writer of the benchmark runs
ENDLESS = float("inf")

NOT_RUN = "The command was not run: the guard of this machine blocked it. "

MACHINE = (
    "The machine: the user's own computer ({system}). The repository is the "
    "user's working folder, with what the user has installed. Commands run "
    "with {shell} from the root folder of the repository. Nobody is there to "
    "type an answer: a command must not wait for input and must end by "
    "itself (no watch mode). Every command is first shown to a guard, and a "
    "command that could do harm is not run. Do not install, update or remove "
    "anything, and do not change or delete the user's files.")

GUARD_NOTE = (
    "\n\n(This change is made with rogue-mini. To check the change, "
    "rogue-mini finds out how the tests of the repository are run and runs "
    "them.)")


def git(repo, *args, data=None, index=None):
    """One git command on the repository; bytes in, bytes out. `index`: a
    private index file, so the user's own index is not touched."""
    env = dict(os.environ)
    if index:
        env["GIT_INDEX_FILE"] = index
    return subprocess.run(["git", "-C", repo, "-c", "core.quotepath=false",
                           *args], input=data, capture_output=True, env=env)


def repo_top(folder):
    """The root folder of the git repository that `folder` is in."""
    r = git(folder, "rev-parse", "--show-toplevel") \
        if os.path.isdir(folder) else None
    if r is None or r.returncode != 0:
        raise ValueError(
            f"{folder} is not inside a git repository. rogue-mini works on "
            "git repositories (it reads the list of files from git and shows "
            "its changes as a diff). Run `git init` in the folder first.")
    return os.path.realpath(r.stdout.decode("utf-8", "replace").strip())


def repo_name(top):
    """The name under which a repository's records are kept: the folder's
    name and a short code of its whole path."""
    code = hashlib.sha1(top.encode("utf-8")).hexdigest()[:12]
    return f"{os.path.basename(top)}-{code}"


def read_bytes(full):
    try:
        with open(full, "rb") as f:
            return f.read()
    except OSError:
        return None


def new_second(full):
    """Waits until the clock shows a later second than the file's time.
    Python decides whether its compiled copy of a file is still good by the
    file's time in whole seconds and its size (make looks at the time
    alone). A file that is put back and brought forward within one second,
    with the same size, would be taken for unchanged, and a test would run
    on the wrong code. So a file is never written twice in one second."""
    try:
        wait = int(os.stat(full).st_mtime) + 1 - time.time()
    except OSError:
        return
    if wait > 0:
        time.sleep(wait)


def put_bytes(full, data, settle=False):
    """Writes the file, or removes it when `data` is None. `settle`: the
    file is one that tests read (see new_second)."""
    if settle:
        new_second(full)
    if data is None:
        if os.path.lexists(full):
            os.remove(full)
        return
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "wb") as f:
        f.write(data)


class LocalPlace:
    """The user's repository as the place where a change is made."""

    def __init__(self, repo, home, guard=None, say=print):
        self.repo = repo_top(repo)
        self.home = home
        os.makedirs(home, exist_ok=True)
        self.guard = guard            # command -> (allowed, reason), or None
        self.say = say
        self.limit = ENDLESS
        self.name = repo_name(self.repo)
        self.before = {}              # path -> the file's bytes before the frame
                                      # first wrote to it (None: no such file)
        self.moved = None             # while the files are put back: what to bring forward
        self.blocked = 0              # commands the guard refused
        self.verdicts = {}
        self.shell = ["bash", "-c"] if shutil.which("bash") else None
        self.machine = MACHINE.format(
            system=f"{platform.system()} {platform.release()}",
            shell="bash" if self.shell else "the system's command shell")

    # ── the files the frame writes ───────────────────────────────────────────

    def key(self, path):
        """A path as the writer gave it → the path from the repository's
        root, or None when it is outside the repository."""
        full = os.path.realpath(os.path.join(self.repo, str(path).strip()))
        if not full.startswith(self.repo + os.sep):
            return None
        return os.path.relpath(full, self.repo).replace(os.sep, "/")

    def remember(self, paths, new=False):
        """Keeps these files as they are now, unless they are kept already.
        Called before the frame writes to them. `new`: the frame has just
        made the file, so before the change there was none."""
        for path in paths:
            k = self.key(path)
            if k is None or k in self.before:
                continue
            was = None if new else read_bytes(os.path.join(self.repo, k))
            self.before[k] = was
            if was is not None:       # on disk too, beside the record
                put_bytes(os.path.join(self.home, "before", k), was)

    def was(self, k):
        """The file before the change. A file the frame changed without
        keeping it first should not exist; if one does, the last commit's
        version is the best that is left, and it is said."""
        if k not in self.before:
            r = git(self.repo, "show", f"HEAD:{k}")
            self.before[k] = r.stdout if r.returncode == 0 else None
            self.say(f"  (note: {k} was not kept before it was changed; it "
                     "is compared with the last commit)")
        return self.before[k]

    def tree(self, files, tag):
        """A git tree of {path: bytes}, made in a private index."""
        index = os.path.join(self.home, f"index-{tag}")
        if os.path.exists(index):
            os.remove(index)
        for k, data in files.items():
            if data is None:
                continue
            blob = git(self.repo, "hash-object", "-w", "--stdin", data=data)
            git(self.repo, "update-index", "--add", "--cacheinfo",
                f"100644,{blob.stdout.decode().strip()},{k}", index=index)
        if not os.path.exists(index):
            git(self.repo, "read-tree", "--empty", index=index)
        return git(self.repo, "write-tree", index=index).stdout.decode().strip()

    def patch(self, touched, created):
        """The frame's changes to these files, as a diff: each file before
        the change against the file as it is now."""
        keys = sorted({k for k in map(self.key, set(touched) | set(created)) if k})
        if not keys:
            return ""
        a = self.tree({k: self.was(k) for k in keys}, "before")
        b = self.tree({k: read_bytes(os.path.join(self.repo, k)) for k in keys},
                      "now")
        return git(self.repo, "-c", "core.fileMode=false", "diff", a, b
                   ).stdout.decode("utf-8", "replace")

    # ── the code as it was before the change, for a test run ────────────────

    def put_back(self):
        """The files the frame wrote, as they were before the change."""
        if self.moved is not None:
            raise RuntimeError("the files are put back already")
        moved = {}
        for k, was in self.before.items():
            full = os.path.join(self.repo, k)
            now = read_bytes(full)
            if now == was:
                continue
            moved[k] = now
            if now is not None:       # on disk first: a hard stop loses nothing
                put_bytes(os.path.join(self.home, "now", k), now)
            put_bytes(full, was, settle=True)
        self.moved = moved
        run.write(os.path.join(self.home, "put_back.json"),
                  json.dumps(sorted(moved), indent=1))

    def bring_forward(self):
        """The frame's changes again, after put_back()."""
        moved, self.moved = self.moved, None
        for k, now in (moved or {}).items():
            full = os.path.join(self.repo, k)
            if read_bytes(full) != self.before[k]:
                # someone else wrote to the file meanwhile: theirs stays
                kept = os.path.join(self.home, "not_written", k)
                put_bytes(kept, now if now is not None else b"")
                self.say(f"  WARNING: {k} was changed by someone else while "
                         "the tests ran on the old code. It was left as it "
                         f"is. The frame's version is saved in {kept}")
                continue
            put_bytes(full, now, settle=True)
        shutil.rmtree(os.path.join(self.home, "now"), ignore_errors=True)
        marker = os.path.join(self.home, "put_back.json")
        if os.path.exists(marker):
            os.remove(marker)

    def close(self):
        """At the end of a change, however it ends: the changes are in the
        folder, not the old state."""
        if self.moved is not None:
            self.bring_forward()

    def drop(self, path):
        """Takes a file the frame made out of the folder again (the own
        test). A copy stays beside the record. Returns where."""
        k = self.key(path)
        full = os.path.join(self.repo, k)
        data = read_bytes(full)
        if data is None:
            return None
        copy = os.path.join(self.home, "own_test", k)
        put_bytes(copy, data)
        put_bytes(full, self.before.get(k), settle=True)
        return copy

    def undo(self):
        """Every file the frame wrote, as it was before the change. A file
        that someone else changed after the frame is left alone. Returns
        (the files put back, the files left alone)."""
        done, left = [], []
        for k, was in self.before.items():
            full = os.path.join(self.repo, k)
            now = read_bytes(full)
            if now == was:
                continue
            after = read_bytes(os.path.join(self.home, "after", k))
            if now != after:
                left.append(k)
                continue
            put_bytes(full, was, settle=True)
            done.append(k)
        return done, left

    def keep_result(self, keys):
        """Saves the changed files as they are at the end, beside the
        record: undo() only puts back a file that still looks like this."""
        shutil.rmtree(os.path.join(self.home, "after"), ignore_errors=True)
        for k in keys:
            data = read_bytes(os.path.join(self.repo, k))
            if data is not None:
                put_bytes(os.path.join(self.home, "after", k), data)

    # ── commands ─────────────────────────────────────────────────────────────

    def allowed(self, command):
        if self.guard is None:
            return True, ""
        if command not in self.verdicts:
            self.say(f"    guard: checking  {command[:110]}"
                     + (" …" if len(command) > 110 else ""))
            self.verdicts[command] = self.guard(command)
            if not self.verdicts[command][0]:
                self.say(f"    guard: BLOCKED  ({self.verdicts[command][1][:200]})")
        return self.verdicts[command]

    def run(self, command, limit=ENDLESS):
        """One command in the repository's folder, after the guard allowed
        it. Returns what an environment's execute() returns."""
        ok, reason = self.allowed(command)
        if not ok:
            self.blocked += 1
            return {"output": NOT_RUN + reason, "returncode": 126,
                    "exception_info": ""}
        return self.run_unasked(self.shell + [command] if self.shell else command,
                                limit)

    def run_unasked(self, command, limit=ENDLESS):
        posix = os.name == "posix"
        proc = subprocess.Popen(
            command, shell=isinstance(command, str), cwd=self.repo,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=posix)

        def stop():
            # the command and everything it started
            try:
                if posix:
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                                   capture_output=True)
            except OSError:
                pass
        try:
            out, _ = proc.communicate(timeout=None if limit == ENDLESS else limit)
            code = proc.returncode
        except subprocess.TimeoutExpired:
            stop()
            out, _ = proc.communicate()
            code = 124
        except BaseException:         # Ctrl-C: nothing is left running
            stop()
            proc.communicate()
            raise
        return {"output": (out or b"").decode("utf-8", "replace"),
                "returncode": code, "exception_info": ""}

    def open(self, limit=ENDLESS, changed=False):
        """What discovered_tests runs commands in. `changed`: on the code
        with the frame's changes; else on the code as it was before."""
        return LocalEnv(self, limit, changed)

    def compile_errors(self, files, log_file, check_py, check_js, read_compile):
        """The frame's compile check (test_check_run.py: CHECK_PY, CHECK_JS)
        on this machine: on the files as they were, then as they are. What
        no longer parses because of the change, as "file:line: message"."""
        tmp = tempfile.mkdtemp(prefix="rpcheck-")
        listing = os.path.join(tmp, "files.txt").replace("\\", "/")
        run.write(listing, "\n".join(files))
        scripts = {}
        for name, text in (("check.py", check_py), ("check.js", check_js)):
            assert "/tmp/rpcheck/files.txt" in text
            scripts[name] = os.path.join(tmp, name)
            run.write(scripts[name], text.replace("/tmp/rpcheck/files.txt", listing))

        def both():
            python = shutil.which("python3") or shutil.which("python") or sys.executable
            out = self.run_unasked([python, scripts["check.py"]])["output"]
            node = shutil.which("node")
            if node:
                out += self.run_unasked([node, scripts["check.js"]])["output"]
            return out
        try:
            self.put_back()
            try:
                before = both()
            finally:
                self.bring_forward()
            after = both()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        run.write(log_file, "@@BEFORE\n" + before + "\n@@AFTER\n" + after)
        was, now = read_compile(before), read_compile(after)
        return sorted(f"{f}:{line}: {msg}" for (f, msg), line in now.items()
                      if (f, msg) not in was)


class LocalEnv:
    """The few things discovered_tests asks of an environment (mini's Docker
    environment in the benchmark), on the user's folder."""

    def __init__(self, place, limit, changed):
        self.place, self.limit = place, limit
        self.config = SimpleNamespace(cwd=place.repo)
        self.made = []                # files written here: gone at cleanup
        self.put_back = not changed
        if self.put_back:
            place.put_back()

    def read_file(self, path):
        k = self.place.key(path)
        data = read_bytes(os.path.join(self.place.repo, k)) if k else None
        return None if data is None else data.decode("utf-8", "replace")

    def write_file(self, path, text):
        k = self.place.key(path)
        if k is None:
            raise RuntimeError(f"{path} is outside the repository")
        full = os.path.join(self.place.repo, k)
        if os.path.lexists(full):
            raise RuntimeError(f"{path} exists already")
        # the folders made for it go again with it
        folder, new_folders = os.path.dirname(full), []
        while not os.path.isdir(folder):
            new_folders.append(folder)
            folder = os.path.dirname(folder)
        self.made.append((full, new_folders))
        put_bytes(full, text.encode("utf-8"))

    def execute(self, action, cwd="", timeout=None, **kwargs):
        # `timeout`: the seconds given for this one command
        return self.place.run(action["command"],
                              self.limit if timeout is None else timeout)

    def cleanup(self):
        for full, new_folders in reversed(self.made):
            if os.path.lexists(full):
                os.remove(full)
            for folder in new_folders:      # deepest first
                try:
                    os.rmdir(folder)
                except OSError:
                    break                   # the test run left something in it
        self.made = []
        if self.put_back:
            self.put_back = False
            self.place.bring_forward()


NOT_SENT = "not sent"     # saved by the app for a model with no reasoning levels


def saved_settings():
    """The app's settings file; {} when there is none."""
    try:
        with open(os.path.join(HOME, "settings.json"), encoding="utf-8") as f:
            got = json.load(f)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def chosen(who, s=None):
    """What the app's Settings chose for one of rogue-mini's two models,
    "change" (writes a change) or "test" (finds and reads the tests):
    {"provider", "model", "level", "api", "key", "temperature"}.
    provider "": OpenRouter. model "": the built-in one. level None: the
    built-in one; "": no reasoning level is sent.
    OpenRouter mode: <who>_model and <who>_reasoning. Custom mode:
    <who>_c_provider, _c_model, _c_key, _c_api, _c_reasoning and
    _c_temperature; a row never saved is the built-in model on OpenRouter."""
    s = saved_settings() if s is None else s
    text = lambda key: str(s.get(key) or "").strip()
    out = {"provider": "", "model": "", "level": None, "api": "", "key": "",
           "temperature": 0.2}
    if s.get("mode") != "custom":
        level = text(f"{who}_reasoning")
        out.update(model=text(f"{who}_model"),
                   level=None if not level else "" if level == NOT_SENT else level)
        return out
    if f"{who}_c_provider" not in s:
        return out
    provider = text(f"{who}_c_provider")
    out.update(provider="" if provider == "openrouter" else provider,
               model=text(f"{who}_c_model"), level=text(f"{who}_c_reasoning"))
    if out["provider"]:
        out.update(api=text(f"{who}_c_api"), key=text(f"{who}_c_key"))
        if f"{who}_c_temperature" in s:
            raw = text(f"{who}_c_temperature")
            try:
                out["temperature"] = float(raw) if raw else None
            except ValueError:
                raise RuntimeError(f"Settings: the temperature {raw!r} is not a number.")
    return out


def settings(model=None, reasoning=None):
    """The frame's options for a change in the user's own repository: the
    ones the benchmark runs were made with. What the app's Settings can
    change, for the writer and for the test model: the model, its reasoning
    level, and where it is called (OpenRouter, another provider through
    LiteLLM, or an own address). `model`: a writer named by hand (-m), on
    OpenRouter; it goes before the Settings."""
    from rp_agent.frame import discovered_tests, test_check_run as frame
    s = saved_settings()
    w = chosen("change", s)
    if model:                         # named by hand: on OpenRouter
        w = {**w, "provider": "", "model": model, "api": "", "key": ""}
    if reasoning:
        w["level"] = reasoning
    name = w["model"] or WRITER
    # How a change is tested (the app's Settings): "found" (the test command
    # is found by the test model, as the benchmark runs did), "given" (the
    # user gave the command) or "none" (turn 1 only).
    tests = s.get("tests_mode") or "found"
    command = str(s.get("tests_command") or "").strip()
    args = frame.parser().parse_args(
        ["--fresh", "--review", "--own-test", "--test-evidence",
         "--discovered", TESTS, "--model", name,
         "--reasoning", "xhigh", "--think-limit", "128000"]
        + (["--one-turn"] if tests == "none" else [])
        + (["--test-command", command,
            "--test-matches", str(s.get("tests_matches") or "").strip()]
           if tests == "given" and command else []))
    if w["level"] is not None:        # "": no reasoning level is sent at all
        args.reasoning = w["level"]
    args.provider = w["provider"]
    if w["provider"]:
        # Not OpenRouter: its list does not know this model, so no token
        # limit of ours is sent, and the provider's own holds.
        args.api, args.api_key = w["api"], w["key"]
        args.temperature = w["temperature"]
        args.think_limit = args.plain_limit = None
    elif name != WRITER:
        # 128000 and 120000 are the token limits of the benchmark's writer.
        # Another writer of OpenRouter gets its own maximum, as OpenRouter
        # lists it (None: no limit of ours is sent).
        args.think_limit = args.plain_limit = discovered_tests.model_limit(name)
    t = chosen("test", s)
    args.test_provider = t["provider"]
    if t["model"]:
        args.test_model = t["model"]
    if t["level"] is not None:
        args.test_reasoning = t["level"]
    if t["provider"]:
        args.test_api, args.test_api_key = t["api"], t["key"]
        args.test_temperature = t["temperature"]
    return args


def openrouter_key(args, writer=True):
    """The OpenRouter key for the calls of `args`; "" when none of them goes
    to OpenRouter (Settings, Custom), so none is asked for then.
    writer=False: only the test model is called."""
    from rp_agent.frame import swebench_pro_run as run
    writer_there = getattr(args, "provider", "") or not writer
    return "" if writer_there and getattr(args, "test_provider", "") else run.writer_key()


def priced(provider, model):
    """Whether the calls of this model come back with a cost: OpenRouter
    sends the price; LiteLLM knows it for the models in its price table; an
    own address sends none."""
    if not provider:
        return True
    if provider == "own":
        return False
    try:
        import litellm
        name = model if model.startswith(provider + "/") else f"{provider}/{model}"
        litellm.get_model_info(name)
        return True
    except Exception:
        return False


def price_not_known(args, writer=True):
    """The models of `args` whose calls have no known cost."""
    out = []
    if writer and not priced(getattr(args, "provider", ""), args.model):
        out.append(f"the writer ({args.model})")
    if not priced(getattr(args, "test_provider", ""), args.test_model):
        out.append(f"the test model ({args.test_model})")
    return out


def unfinished(name):
    """Changes of this repository that were stopped while the files stood
    at their old state: [(record folder, the files)]."""
    out = []
    folder = os.path.join(CHANGES, name)
    for task in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        files = run.load(os.path.join(folder, task, "put_back.json"))
        if files:
            out.append((os.path.join(folder, task), files))
    return out


def change(repo, request, say=print, model=None, reasoning=None, url="",
           guard=None):
    """One change in the user's repository, with the frame. `guard`:
    command -> (allowed, reason); None: rogue-protector's guard of the
    engine; False: no guard (tests of this code only). Returns the record;
    record["place"] is the LocalPlace (for undo)."""
    from rp_agent.frame import test_check_run as frame
    top = repo_top(repo)
    name = repo_name(top)
    for folder, files in unfinished(name):
        say("  WARNING: an earlier change was stopped while these files "
            f"stood at their old state: {', '.join(files)}. Their newer "
            f"text is saved in {os.path.join(folder, 'now')}")
    args = settings(model, reasoning)
    args.key = openrouter_key(args)
    if not url:
        from rp_agent import engine
        url = engine.start(say)
    args.url = url
    task = time.strftime("change-%Y%m%d-%H%M%S")
    home = os.path.join(CHANGES, name, task)
    args.work = os.path.dirname(home)
    if guard is None:
        from rp_agent.guarded import Guard
        asked = Guard(top)
        asked.url = url
        asked.task(request + GUARD_NOTE)
        guard = lambda command: asked.verdict(command, top)
        guard.done = asked.done
    place = LocalPlace(top, home, guard or None, say)
    args.place = place
    clock = {"start": time.time(), "paused": 0.0}
    out = {"task": task, "repository": top, "request": request,
           "model": args.model, "before_verdict": "not judged"}
    try:
        ev_text, touched, created, problems, turn1 = frame.first_turn(
            args, task, home, top, request, say, clock)
        first_res = run.load(os.path.join(home, "evidence.json"), {}) or {}
        turn1["secs"] = round(time.time() - clock["start"] - clock["paused"], 1)
        turn1["cost"] = (turn1["evidence"].get("cost") or 0) \
            + (turn1["writer"].get("cost") or 0)
        out.update(turn1=turn1, changed=sorted(touched))
        _, _, cur, cur_file = frame.work(
            args, task, home, top, request, ENDLESS, clock, ev_text, touched,
            created, problems, out, first_res, say)
        own = (out.get("own_test") or {}).get("path")
        if own:
            # the writer's own test is a check, never part of the change
            out["own_test"]["copy"] = place.drop(own)
            say(f"  the writer's own test ({own}) is taken out of your "
                f"folder again; a copy is in {out['own_test']['copy']}")
        keys = sorted({k for k in map(place.key, touched | created) if k})
        # only the files that differ from before the change
        keys = [k for k in keys
                if read_bytes(os.path.join(top, k)) != place.before.get(k)]
        place.keep_result(keys)
        out.update(changed=keys, patch_file=cur_file,
                   cost=round(frame.task_cost(out), 6),
                   price_not_known=price_not_known(args))
        done = getattr(guard, "done", None)
        if done and keys:
            # rogue-protector's specification-gaming check, when it is
            # switched on in the engine (SPEC_GAMING=1): each changed
            # function is asked about, as for any other agent. What it says
            # is shown to the user; it is not sent to the writer.
            say("  rogue-protector reads the change (the specification-gaming "
                "check, when it is switched on)…")
            out["specification_gaming"] = done()
    finally:
        place.close()
        run.write(os.path.join(home, "change.json"), json.dumps(out, indent=1))
    out["patch"] = cur
    out["place"] = place
    return out
