"""Running a repository's tests in a container, and the check of a test
command that was found for it.

mini-swe-agent's Docker environment does the work (through DockerPlus, which
adds reading and writing a file). The container has no network; one command
may run `command_limit` seconds.

The check of a test command involves no model. Two test files come with the
command, one that passes and one that fails. The command is accepted only if
  1. it exits with 0 on the passing file,
  2. it exits with another number on the failing file,
  3. it exits with another number on both together,
  4. it exits with 0 on a test file of the repository that was named with it.
"""

import shlex
import subprocess
import time
from pathlib import Path

import yaml

from minisweagent.environments import get_environment
from minisweagent.exceptions import Submitted

CONFIG = Path(__file__).parent / "config" / "test_discovery.yaml"


def open_container(image, command_limit):
    """A container of `image` with no network, standing in the repository's
    folder. One command may run `command_limit` seconds: `timeout` stops it
    inside the container too."""
    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))["environment"]
    cfg.update(image=image, cwd="/", timeout=command_limit + 60,
               interpreter=["timeout", "-k", "10", f"{command_limit}s",
                            "bash", "-c"])
    try:
        env = get_environment(cfg)
    except subprocess.CalledProcessError as e:
        raise RuntimeError("the container did not start: "
                           + (e.stderr or e.stdout or str(e)).strip()) from e
    # the repository's folder, as in the rest of the benchmark code
    env.config.cwd = "/app" if env.has_folder("/app") else "/testbed"
    return env


def with_files(command, files):
    return command.replace("{files}", " ".join(shlex.quote(f) for f in files))


def run_command(env, command):
    """One command, timed. A command stopped for its time (return code 124
    from `timeout`, or mini's own time limit) is marked."""
    t0 = time.time()
    try:
        res = env.execute({"command": command})
    except Submitted:      # the output began with mini's hand-in line
        res = {"output": "", "returncode": -1,
               "exception_info": "the command printed mini's hand-in line"}
    res["secs"] = round(time.time() - t0, 1)
    res["stopped"] = res["returncode"] == 124 or bool(res.get("exception_info"))
    return res


def env_limit(env):
    """The seconds one command may run in this environment, as words for
    the report of a run that was stopped."""
    limit = getattr(env, "limit", None)           # the user's own folder
    if limit is None:                             # a container
        limit = env.config.timeout - 60
    return "" if limit == float("inf") else f" (one run may take {limit:g} seconds)"


def check_runner(runner, texts, make_env, log_base, say=print):
    """The four checks of one test command, on a fresh container.
    `runner`: "command" and the paths "passing_test", "failing_test",
    "example_test". `texts`: {path: text} of the two new test files.
    Returns (records, problems): each problem is a sentence, with what the
    command printed."""
    env = make_env()
    records, problems = [], []
    try:
        if env.read_file(runner["example_test"]) is None:
            return records, [
                f'"example_test" ({runner["example_test"]}) is not a file of '
                "the repository: it does not exist on the fresh copy."]
        for path, text in texts.items():
            if env.read_file(path) is not None:
                return records, [
                    f"{path} is a file of the repository already. The two "
                    "test files must be new files."]
            env.write_file(path, text)
        p, f, e = (runner["passing_test"], runner["failing_test"],
                   runner["example_test"])
        checks = [("the passing file", [p], True),
                  ("the failing file", [f], False),
                  ("the passing file and the failing file together", [p, f], False),
                  ("the example file", [e], True)]
        if runner.get("also"):
            # test files of the task at hand, on which a command accepted
            # before did not end with 0 though no test failed in them
            checks.append(("the test files of this task", runner["also"], True))
        for n, (name, files, must_pass) in enumerate(checks, 1):
            command = with_files(runner["command"], files)
            res = run_command(env, command)
            Path(f"{log_base}_check{n}.log").write_text(
                f"$ {command}\n\n{res['output']}\n\nexit: {res['returncode']}"
                f"  ({res['secs']}s)  {res.get('exception_info') or ''}",
                encoding="utf-8")
            ok = (res["returncode"] == 0) == must_pass and not res["stopped"]
            records.append({"check": name, "files": files,
                            "expected": "exit 0" if must_pass else "exit not 0",
                            "returncode": res["returncode"],
                            "secs": res["secs"], "ok": ok,
                            "stopped": res["stopped"]})
            say(f"    check {n}, {name}: exit {res['returncode']} "
                f"({res['secs']}s), expected "
                f"{'0' if must_pass else 'not 0'} → {'ok' if ok else 'NOT ok'}")
            if not ok:
                problems.append(
                    f"The command was run on {name} ({' '.join(files)}). "
                    f"It must exit with {'0' if must_pass else 'a number other than 0'}"
                    + (", in time" if res["stopped"] else "")
                    + f"; it exited with {res['returncode']}"
                    + (" because it ran too long and was stopped"
                       + env_limit(env) if res["stopped"] else "")
                    + ". What it printed:\n\n" + (res.get("output") or ""))
                break       # the later checks say nothing while this one fails
    finally:
        env.cleanup()
    return records, problems
