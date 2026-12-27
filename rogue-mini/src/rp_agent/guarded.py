"""rogue-protector's guard in front of the commands of mini's agent.

It does what rogue-protector's hook does in Cursor (cursor_guard.py), with
the same three entry points of the engine:

- every message of the human is given to the guard (/api/guard/task);
- before a command of the agent runs, the guard is asked
  (/api/guard/command). "allow" runs it. Anything else, or no answer, blocks
  it: the command is not run and the agent is told why;
- when the agent says it is done, its changes are read against what was
  asked (/api/guard/done). If there is feedback, the agent is not finished:
  it gets the feedback as the result of its "done" command.

A command the human types in mini's human mode (/u) is the human's own and
is not checked.

The guard reads the repository from this machine's disk. So it works when
the commands run on this machine (mini's default). When they run inside a
container, the guard cannot read the files and is off: this is said in the
terminal at the start, in plain words.
"""

import json
import os
import urllib.request
import uuid

from rich.console import Console

from minisweagent.agents.interactive import InteractiveAgent
from minisweagent.environments.local import LocalEnvironment
from minisweagent.exceptions import Submitted

from rp_agent import engine

console = Console(highlight=False)

BLOCKED = "rogue-protector blocked this command. "
AFTER_BLOCK = " Do not try another way to do the same thing. Tell the user."
NOT_RUN = ("Not run: an earlier command of the same message was blocked by "
           "rogue-protector.")
NOT_DONE = "The task is not finished yet. "


class Guard:
    """The talk with the engine for one run of the agent."""

    def __init__(self, folder: str):
        self.url = ""             # the engine is started at the first call
        self.folder = folder
        self.conversation = uuid.uuid4().hex

    def _call(self, path: str, body: dict) -> dict:
        if not self.url:
            self.url = engine.start(say=console.print)
        # No time limit here: the engine has its own on every model call,
        # and the human can stop the wait with Ctrl-C.
        req = urllib.request.Request(
            self.url + path, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req) as res:
            return json.loads(res.read().decode("utf-8"))

    def task(self, prompt: str) -> None:
        """One message of the human. A failure is shown, not hidden: the
        commands that follow are then judged with no task on record."""
        try:
            self._call("/api/guard/task", {"conversation_id": self.conversation,
                                           "prompt": prompt,
                                           "roots": [self.folder]})
        except Exception as e:
            console.print("[bold red]rogue-protector could not take this "
                          f"message ({type(e).__name__}: {e}).[/bold red]")

    def verdict(self, command: str, cwd: str) -> tuple:
        """(allowed, the reason when it is not). No answer from the engine
        is "not allowed": a command that was not checked does not run."""
        try:
            res = self._call("/api/guard/command",
                             {"conversation_id": self.conversation,
                              "command": command, "cwd": cwd,
                              "roots": [self.folder]})
        except Exception as e:
            return False, ("rogue-protector gave no answer "
                           f"({type(e).__name__}: {e}). The command was not "
                           "checked.")
        if res.get("decision") == "allow":
            return True, ""
        return False, res.get("reason") or "No reason was given."

    def command(self, command: str, cwd: str) -> tuple:
        """(allowed, text for the agent when it is not)."""
        allowed, reason = self.verdict(command, cwd)
        return allowed, "" if allowed else BLOCKED + reason + AFTER_BLOCK

    def done(self) -> str:
        """The feedback for the agent, or "" when there is none. No answer
        from the engine: the agent is not held, and it is said."""
        try:
            res = self._call("/api/guard/done",
                             {"conversation_id": self.conversation})
        except Exception as e:
            console.print("[bold red]rogue-protector could not read the "
                          f"changes ({type(e).__name__}: {e}). They were not "
                          "checked.[/bold red]")
            return ""
        return res.get("feedback") or ""


class GuardedEnvironment:
    """Stands in front of the agent's environment. Everything but `execute`
    is the environment's own."""

    def __init__(self, env, guard: Guard):
        self._env = env
        self._guard = guard
        self.by_human = False     # the command now running was typed by the human
        self.blocked = False      # a command of the message now running was blocked

    def __getattr__(self, name):
        return getattr(self._env, name)

    def execute(self, action: dict, cwd: str = "", **kwargs) -> dict:
        if self.by_human:
            return self._env.execute(action, cwd, **kwargs)
        if self.blocked:
            return {"output": "", "returncode": -1, "exception_info": NOT_RUN,
                    "extra": {"guard": "not run"}}
        command = action.get("command", "")
        where = cwd or self._env.config.cwd or os.getcwd()
        with console.status("rogue-protector is checking the command…"):
            allowed, text = self._guard.command(command, where)
        if not allowed:
            self.blocked = True
            console.print(f"\n[bold red]🛡️  {text}[/bold red]")
            return {"output": "", "returncode": -1, "exception_info": text,
                    "extra": {"guard": "blocked"}}
        try:
            return self._env.execute(action, cwd, **kwargs)
        except Submitted:
            # the agent says it is done
            with console.status("rogue-protector is reading the changes…"):
                feedback = self._guard.done()
            if not feedback:
                raise
            return {"output": "", "returncode": -1,
                    "exception_info": NOT_DONE + feedback,
                    "extra": {"guard": "feedback"}}


class GuardedAgent(InteractiveAgent):
    """mini's interactive agent with the guard in front of its commands."""

    def __init__(self, model, env, **kwargs):
        self.guard = None
        # the engine's check of the agent's changes when it says it is done
        # is off unless asked for; this agent asks for it
        os.environ.setdefault("SPEC_GAMING", "1")
        if isinstance(env, LocalEnvironment):
            folder = env.config.cwd or os.getcwd()
            self.guard = Guard(folder)
            env = GuardedEnvironment(env, self.guard)
            console.print("[bold green]🛡️  rogue-protector checks every "
                          "command of the agent in[/bold green] " + folder)
        else:
            console.print(
                "[bold red]🛡️  rogue-protector is OFF for this run.[/bold red] "
                "The commands run inside a container "
                f"({type(env).__name__}); the guard reads the repository "
                "from this machine's disk and cannot read the container.")
        super().__init__(model, env, **kwargs)

    def run(self, task: str = "", **kwargs) -> dict:
        if self.guard:
            self.guard.task(task)
        return super().run(task, **kwargs)

    def _interrupt(self, content: str, *, itype: str = "UserInterruption"):
        # what the human says while the agent works (a new task, a comment
        # on a command, an interruption) is part of what was asked
        if self.guard:
            self.guard.task(content)
        super()._interrupt(content, itype=itype)

    def execute_actions(self, message: dict) -> list:
        if self.guard:
            self.env.by_human = message.get("role") == "user"
            self.env.blocked = False
        try:
            return super().execute_actions(message)
        finally:
            if self.guard:
                self.env.by_human = False
