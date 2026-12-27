# Where this folder comes from

rogue-mini is a folder inside the rogue-protector repository. It is started
by the app's rogue-mini tab (a terminal), or from a terminal by hand.

This folder is mini-swe-agent, whole:
https://github.com/SWE-agent/mini-swe-agent at commit 04d809c (2026-09-03),
MIT licence (LICENSE.md). One line of it is changed (see below).

What DevLoops added, and nothing else:

| Path | What |
|---|---|
| `src/rp_agent/` | Our code on top of mini (rogue-protector) |
| `src/rp_agent/engine.py` | Finds rogue-protector's engine: the one the app runs, or it starts the one in the repository |
| `src/rp_agent/router.py` | mini's interactive interface in front of rogue-mini's three ways: a question, a change, something to run |
| `src/rp_agent/frame/` | The frame that makes a change (the benchmark's code), and `local.py`: the same frame on the user's own repository |
| `src/rp_agent/guarded.py` | The talk with rogue-protector's guard; and mini's own agent loop with the guard in front of its commands (not the default) |
| `src/rp_agent/run.py` | The `mini` command: mini's own, after the saved OpenRouter key is handed to it |
| `pyproject.toml` | The `rp_agent` package and its files; the commands `rogue-mini-setup` and `rogue-mini`; `mini` and `mini-swe-agent` start through `rp_agent.run`; the packages to install: mini's own, without `datasets` (now the extra `swebench`) |
| `ENGINE_DIFFS.md` | Two additions to rogue-protector's engine that rogue-mini needs |
| `UPSTREAM.md` | This file |

One line of mini under `src/minisweagent/` is changed, in
`src/minisweagent/agents/__init__.py`: the name `interactive` gives
`rp_agent.router.RouterAgent` (mini's interactive interface, with
rogue-mini's three ways in place of mini's agent loop). It is changed
there, and not only in our own start command, so that every way of starting
mini's interactive agent gives rogue-mini's.
mini's own test of that name is changed to match
(`tests/agents/test_init.py`, two lines).

A newer mini can be taken by replacing `src/minisweagent/` and making that
one-line change again. Until it is made, mini's own agent loop runs,
WITHOUT rogue-mini's frame and guard.

The evidence engine is rogue-protector's own; rogue-mini holds no copy of
it. The settings (the keys) are the app's: `~/.rogue-protector/settings.json`.
