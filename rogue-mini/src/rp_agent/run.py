"""The `mini` command of rogue-mini.

It is mini-swe-agent's own command, unchanged. Two things are done before
it starts:

1. The OpenRouter key saved with `rogue-mini-setup` is handed to mini,
   inside this process only. So the key is asked for once and kept in one
   place (~/.rogue-protector/settings.json), and mini's own first-time
   question for a key, which shows the key on the screen, is not needed.
   A key already set as OPENROUTER_API_KEY is left as it is.
2. When no model is named, the writer of the benchmark runs is taken.
"""

import json
import os
import signal
import sys
from pathlib import Path


def _saved() -> dict:
    """The app's settings file."""
    try:
        text = (Path.home() / ".rogue-protector" / "settings.json").read_text("utf-8")
        got = json.loads(text)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


_settings = _saved()
if not os.environ.get("OPENROUTER_API_KEY"):
    _key = _settings.get("openrouter_key") or ""
    if _key:
        os.environ["OPENROUTER_API_KEY"] = _key
# mini's own first-time setup is never shown: the key belongs to the app's
# settings. With no key saved, a change says so when it is asked for.
os.environ.setdefault("MSWEA_CONFIGURED", "true")
# The writer of a change is named by hand (-m, or MSWEA_MODEL_NAME), or else
# chosen in the app's Settings, which each change reads (frame/local.py); with
# nothing chosen there it is the model the benchmark runs were made with.
# mini itself wants a name when it starts: it gets that last one.
os.environ["ROGUE_MINI_MODEL_NAMED"] = "1" if os.environ.get("MSWEA_MODEL_NAME") or any(
    a in ("-m", "--model") or a.startswith("--model=") for a in sys.argv[1:]) else ""
os.environ.setdefault("MSWEA_MODEL_NAME", "openrouter/anthropic/claude-opus-5.5")

# When the terminal goes away (the app's tab is stopped, the window is
# closed), the program is told to hang up. It then stops the way Ctrl-C
# stops it: a test run is ended and the user's files are left in order.
if hasattr(signal, "SIGHUP"):
    def _hang_up(*_):
        raise KeyboardInterrupt
    signal.signal(signal.SIGHUP, _hang_up)

# mini asks for the first task before it starts its agent. rogue-mini asks
# for every message the same way, in its own words, so mini's first
# question is skipped (unless a task is given with -t).
if __name__ == "__main__" or os.path.basename(sys.argv[0]) in (
        "mini", "mini-swe-agent", "rogue-mini"):
    if not any(a in ("-t", "--task", "--help") for a in sys.argv[1:]):
        sys.argv += ["--task", " "]

from minisweagent.run.mini import app  # noqa: E402,F401

if __name__ == "__main__":        # python -m rp_agent.run (the app's terminal tab)
    app()
