"""The evidence engine that rogue-mini works with.

The engine is rogue-protector's own (codebase_qa_service.py and the files
beside it); rogue-mini has no copy of it. rogue-mini is a folder inside the
rogue-protector repository, so the engine is found two folders above this
package.

Inside the rogue-protector app the engine runs already: the app starts
rogue-mini with the engine's address (ROGUE_PROTECTOR_URL), and that engine
is used. From a plain terminal, or for a benchmark run, rogue-mini starts
the engine itself on a free port and stops it when the run ends.

The engine keeps its settings and data in the user's home folder:
~/.rogue-protector/ (settings.json with the key, the indexes of the
repositories, its log).
"""

import atexit
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

# rogue-protector/rogue-mini/src/rp_agent/engine.py → rogue-protector
# (ROGUE_PROTECTOR_CODE names another folder that holds the engine)
CODE = Path(os.environ.get("ROGUE_PROTECTOR_CODE")
            or Path(__file__).resolve().parents[3])
HOME = Path.home() / ".rogue-protector"
ERRORS = HOME / "rogue-mini-engine-errors.txt"

_running = {}


def answers(url):
    try:
        urllib.request.urlopen(url + "/app/settings", timeout=5).read()
        return True
    except urllib.error.HTTPError:
        return True
    except Exception:
        return False


def start(say=print):
    """Starts the engine and returns its address. It waits until the engine
    answers; the wait has no time limit and ends when the engine answers or
    when its process ends. The engine is stopped when this program ends."""
    if _running:
        return _running["url"]
    # an engine that runs already (the rogue-protector app starts rogue-mini
    # with its own engine's address): that one is used, and none is started
    given = os.environ.get("ROGUE_PROTECTOR_URL", "").strip().rstrip("/")
    if given:
        return given
    if not (CODE / "codebase_qa_service.py").is_file():
        raise RuntimeError(
            f"rogue-protector's engine was not found in {CODE}. rogue-mini "
            "is a folder inside the rogue-protector repository and uses its "
            "engine; set ROGUE_PROTECTOR_CODE to the folder that holds "
            "codebase_qa_service.py when it is somewhere else.")
    HOME.mkdir(parents=True, exist_ok=True)
    with socket.socket() as s:                 # a port that is free right now
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    say("starting the evidence engine…")
    with open(ERRORS, "ab") as err:
        proc = subprocess.Popen(
            [sys.executable, str(CODE / "codebase_qa_service.py")],
            cwd=str(HOME),
            env={**os.environ, "PORT": str(port), "PYTHONUTF8": "1",
                 "PYTHONIOENCODING": "utf-8"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=err)
    while not answers(url):
        if proc.poll() is not None:
            tail = ERRORS.read_text(encoding="utf-8", errors="replace")[-3000:]
            raise RuntimeError(
                "the evidence engine did not start (exit code "
                f"{proc.returncode}). The end of {ERRORS}:\n{tail}")
        time.sleep(0.5)
    _running.update(url=url, proc=proc)
    atexit.register(stop)
    return url


def stop():
    proc = _running.pop("proc", None)
    _running.clear()
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
