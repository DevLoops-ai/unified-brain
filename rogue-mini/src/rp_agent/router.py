"""rogue-mini behind mini's interactive interface.

What the user types is sent one of three ways. One call of the engine's
judge picks the way (/api/guard/route); /ask, /change or /run in front of
a message picks it by hand.

  a question         the engine's own question answering, on its evidence
  a change           the frame: evidence, three writer turns at most, the
                     checks between them (rp_agent/frame)
  something to run   two calls of the test model with the commands between
                     them: one names the commands, one reads what they
                     printed. No loop.

Nothing is kept from one message to the next, and no call gets a
conversation: every call is one new message. mini's own agent loop, which
sends the whole conversation again at every step, is not used.

Every command a model asks for is shown to rogue-protector's guard before
it runs. In mini's confirm mode the user is asked as well. A command the
user types in human mode (/u) is the user's own and runs as it is.

The model named when mini is started (-m, or MSWEA_MODEL_NAME) is the
writer of a change. It is reached through OpenRouter.
"""

import json
import os
import time
import urllib.parse
import urllib.request

from rich.console import Console
from rich.rule import Rule
from rich.syntax import Syntax

from minisweagent.agents.interactive import InteractiveAgent
from minisweagent.environments.local import LocalEnvironment

from rp_agent import engine
from rp_agent.guarded import Guard

console = Console(highlight=False)

ROUTES = {"question": "a question", "change": "a change",
          "run": "something to run"}
BY_HAND = {"/ask": "question", "/change": "change", "/run": "run"}

WELCOME = (
    "[bold green]rogue-mini[/bold green] in {folder}\n"
    "Type a question, a change, or something to run. Each message stands "
    "alone: nothing is kept from the one before.\n"
    "[bold]/ask[/bold], [bold]/change[/bold] or [bold]/run[/bold] in front "
    "of a message picks the way yourself · [bold]/undo[/bold] takes the "
    "last change back · [bold]/h[/bold] mini's modes · [bold]Enter[/bold] "
    "on an empty line quits")

RUN_SYSTEM = ("You help a person who works in a software repository by "
              "naming the commands to run for what they ask. You answer "
              "with one JSON object only, with no other text.")

RUN_ASK = """## What the person asked

{request}

## The repository

Files in its root folder:

{root}

Its folders, two levels deep, with the number of files under each:

{tree}
{tests}
## The machine

{machine}

## What to answer

One JSON object:

{{
  "commands": ["the commands to run, in order; each is run by itself from the root folder of the repository"],
  "say": "when no command can do what was asked, or the person must do something first: one or two plain sentences for the person; else empty"
}}

Name only the commands that are needed for what was asked, and commands \
that print little. What they print is read afterwards and told to the \
person; you are not asked again."""

RUN_TESTS = """
The test commands that were found for this repository (the text {{files}} \
stands for the paths of test files):

{commands}
"""

TELL_SYSTEM = ("You tell a person what the commands they asked for showed. "
               "Plain text, short, in the person's own language. Say first "
               "whether it worked. Quote the lines that matter. Do not "
               "invent anything that the output does not show.")

TELL_ASK = """## What the person asked

{request}

## The commands that were run, and what they printed

{runs}"""


def post(url, body=None):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode("utf-8") if body is not None else b"",
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req) as res:
        return json.loads(res.read().decode("utf-8"))


class RouterAgent(InteractiveAgent):
    """mini's interactive agent with rogue-mini's three ways in place of its
    loop."""

    def __init__(self, model, env, **kwargs):
        super().__init__(model, env, **kwargs)
        self.on_this_machine = isinstance(env, LocalEnvironment)
        self.top = ""
        self.url = ""
        self.last = None              # the place of the last change, for /undo
        name = getattr(getattr(model, "config", None), "model_name", "")
        name = name if isinstance(name, str) else ""
        name = name[len("openrouter/"):] if name.startswith("openrouter/") else name
        # A writer named by hand (-m, or MSWEA_MODEL_NAME) goes before the
        # app's Settings. With none named, each change reads the Settings.
        self.writer = name if os.environ.get("ROGUE_MINI_MODEL_NAMED") else ""

    # ── the conversation with the user ───────────────────────────────────────

    def run(self, task: str = "", **kwargs) -> dict:
        from rp_agent.frame import local
        if not self.on_this_machine:
            console.print(
                "[bold red]rogue-mini's ways need the repository on this "
                "machine.[/bold red] The commands of this run go into a "
                f"container ({type(self.env).__name__}), so mini's own agent "
                "loop runs instead, WITHOUT rogue-mini's frame and guard.")
            return super().run(task, **kwargs)
        self.messages = []
        try:
            self.top = local.repo_top(self.env.config.cwd or os.getcwd())
        except ValueError as e:
            console.print(f"[bold red]{e}[/bold red]")
            return self.leave("NoRepository")
        console.print(WELCOME.format(folder=self.top))
        request = task
        while True:
            request = (request or "").strip()
            if request:
                console.print(Rule())
                try:
                    self.one(request)
                except KeyboardInterrupt:
                    console.print("\n[bold yellow]Stopped.[/bold yellow] "
                                  "What was changed so far is in your folder; "
                                  "/undo takes a change back.")
                except SystemExit as e:           # no key is saved
                    console.print(f"[bold red]{e}[/bold red] Save an "
                                  "OpenRouter key in the app's Settings tab "
                                  "first (or run rogue-mini-setup).")
                except Exception as e:
                    console.print(f"[bold red]{type(e).__name__}: {e}[/bold red]")
                finally:
                    self.save(self.config.output_path)
            request = self.next_request()
            if request is None:
                return self.leave("Submitted")

    def leave(self, status):
        extra = {"exit_status": status, "submission": ""}
        self.messages.append({"role": "exit", "content": "", "extra": extra})
        self.save(self.config.output_path)
        return extra

    def next_request(self):
        """The next message of the user, or None to quit."""
        if not self.config.confirm_exit or not self._stdin_is_interactive():
            return None
        while True:
            if self.config.mode == "human":
                typed = self._prompt_and_handle_slash_commands(
                    "\n[bold yellow]human mode[/bold yellow] (your own "
                    "command; /c or /y to leave)\n[bold yellow]>[/bold yellow] ")
                if typed.strip() and typed not in self._MODE_COMMANDS_MAPPING:
                    out = self.env.execute({"command": typed})
                    console.print(out.get("output") or "", markup=False)
                    console.print(f"[dim]exit code {out.get('returncode')}[/dim]")
                continue
            typed = self._prompt_and_handle_slash_commands(
                "\n[bold green]What next?[/bold green] (Enter to quit)\n"
                "[bold yellow]>[/bold yellow] ").strip()
            if typed in self._MODE_COMMANDS_MAPPING:
                continue
            if typed == "/undo":
                self.undo()
                continue
            return typed or None

    def said(self, role, text, **extra):
        """For the record that mini saves. It is sent to no model."""
        self.messages.append({"role": role, "content": text, "extra": extra})

    def one(self, request):
        route = None
        for word, name in BY_HAND.items():
            if request == word or request.startswith(word + " "):
                route, request, how = name, request[len(word):].strip(), "your choice"
        if not request:
            return
        self.said("user", request)
        if route is None:
            route, how = self.route_of(request)
        console.print(f"[bold]→ {ROUTES[route]}[/bold] [dim]({how})[/dim]")
        t0 = time.time()
        {"question": self.answer, "change": self.change,
         "run": self.run_something}[route](request)
        console.print(f"[dim]({time.time() - t0:.0f}s; this session "
                      f"${self.cost:.4f})[/dim]")

    def engine(self):
        if not self.url:
            self.url = engine.start(say=console.print)
        return self.url

    def route_of(self, request):
        """(the way, how it was chosen). The judge's choice; when the judge
        gives none, the user is asked."""
        try:
            with console.status("the judge reads the message…"):
                got = post(self.engine() + "/api/guard/route", {"prompt": request})
            if got.get("route") in ROUTES:
                return got["route"], "the judge's choice"
            why = "the judge gave no answer"
        except Exception as e:
            why = f"the judge could not be asked: {type(e).__name__}: {e}"
        if not self._stdin_is_interactive():
            raise RuntimeError(why + ". Put /ask, /change or /run in front "
                               "of the message.")
        while True:
            typed = self._prompt_and_handle_slash_commands(
                f"[yellow]{why}.[/yellow] Is this a question ([bold]q[/bold]), "
                "a change ([bold]c[/bold]) or something to run "
                "([bold]r[/bold])?\n[bold yellow]>[/bold yellow] ").strip().lower()
            for name in ROUTES:
                if typed and name.startswith(typed):
                    return name, "your choice"

    # ── the guard, and the user in confirm mode ──────────────────────────────

    def guard_for(self, request, note=""):
        """command -> (allowed, reason) for the commands of one message."""
        asked = Guard(self.top)
        asked.url = self.engine()
        asked.task(request + note)

        def guard(command):
            with console.status("rogue-protector is checking the command…"):
                ok, why = asked.verdict(command, self.top)
            if ok and self._should_ask_confirmation(command):
                typed = self._prompt_and_handle_slash_commands(
                    "[bold yellow]Run this command?[/bold yellow] "
                    "[green][bold]Enter[/bold] to run it[/green], [red]anything "
                    "else to refuse[/red] (/y: do not ask again)\n"
                    f"  {command}\n[bold yellow]>[/bold yellow] ").strip()
                if typed not in ("", "/y"):
                    return False, "The user did not allow this command."
            return ok, why
        guard.done = asked.done
        return guard

    # ── a question ───────────────────────────────────────────────────────────

    def answer(self, request):
        url = self.engine()
        folder = urllib.parse.quote(self.top)
        got = post(f"{url}/api/qa/repo?folder={folder}")
        if got.get("error"):
            raise RuntimeError("the engine did not take the folder: " + got["error"])
        req = urllib.request.Request(
            url + "/ask/stream", data=json.dumps({"question": request}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        text, problem, figures = [], "", {}
        with urllib.request.urlopen(req) as res:
            for raw in res:
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                try:
                    event = json.loads(line[5:])
                except ValueError:
                    continue
                kind = event.get("type")
                if kind == "status" and not text:
                    console.print(f"[dim]{event.get('message')}[/dim]")
                elif kind == "answer_chunk":
                    if not text:
                        console.print()
                    text.append(event.get("text") or "")
                    console.print(text[-1], end="", markup=False)
                elif kind == "error":
                    problem = str(event.get("message"))
                elif kind == "metrics":
                    figures = event.get("metrics") or {}
        console.print()
        if problem:
            raise RuntimeError(problem)
        # The cost the engine knows: the judge's (the evidence), and the
        # writer's too when the writer's prices are set in the engine
        # (WRITER_PRICE_IN and WRITER_PRICE_OUT).
        whole = figures.get("total_cost")
        cost = whole if whole is not None else figures.get("jev_cost") or 0
        self.cost += cost
        console.print(f"[dim]cost ${cost:.4f}" + (
            "" if whole is not None else
            " (the evidence only; the writer's cost is not known here)") + "[/dim]")
        self.n_calls += 1
        self.said("assistant", "".join(text), way="question", cost=cost)

    # ── a change ─────────────────────────────────────────────────────────────

    def change(self, request):
        from rp_agent.frame import local
        say = lambda line: console.print(line, markup=False)
        out = local.change(self.top, request, say=say, model=self.writer or None,
                           url=self.engine(),
                           guard=self.guard_for(request, local.GUARD_NOTE))
        self.last = out["place"]
        self.cost += out.get("cost") or 0
        self.n_calls += 1 + (out.get("writer_calls") or 0)
        console.print()
        if out["patch"].strip():
            console.print(Syntax(out["patch"], "diff", background_color="default"))
            end = (f"Changed in your folder: {', '.join(out['changed'])}. "
                   "Nothing is committed. /undo takes the change back.")
        else:
            end = "Nothing was changed."
        checks = out.get("turns") or []
        last = checks[-1] if checks else {}
        still = [x for x in ("broke", "compile_errors", "own_failed") if last.get(x)]
        if checks and not last.get("writer") and not still:
            end += " The checks found nothing wrong."
        elif still:
            end += (" WARNING: after the last turn a check still reported "
                    "something (" + ", ".join(still) + "); see the lines above.")
        if out.get("one_turn"):
            end += " No test and no check was run (Settings: no tests)."
        if not (out.get("discovery") or {}).get("accepted", True):
            end += (" The test command given in Settings did not pass its "
                    "check, so no test was run."
                    if "was given" in str((out.get("discovery") or {}).get("ended"))
                    else " No test command was found for this repository, "
                         "so no test was run.")
        console.print(f"[bold]{end}[/bold]")
        said = out.get("specification_gaming")
        if said:
            console.print("\n[bold yellow]rogue-protector's specification-"
                          "gaming check on this change:[/bold yellow]")
            console.print(said, markup=False)
        console.print(f"[dim]cost ${out.get('cost') or 0:.4f}"
                      + self.unpriced(out.get("price_not_known"))
                      + f" · the record: {out['place'].home}[/dim]")
        self.said("assistant", end, way="change", changed=out["changed"],
                  record=out["place"].home, cost=out.get("cost"))

    def undo(self):
        if self.last is None:
            console.print("No change was made in this session.")
            return
        done, left = self.last.undo()
        for k in done:
            console.print(f"  put back: {k}")
        for k in left:
            console.print(f"  [yellow]left alone (changed since): {k}[/yellow]")
        if not done and not left:
            console.print("The files are as they were before the change already.")
        self.said("user", "/undo", put_back=done, left_alone=left)

    @staticmethod
    def unpriced(models):
        """What is said beside a cost when some calls have no known price."""
        return (f" (without the calls of {' and '.join(models)}: their price "
                "is not known)") if models else ""

    # ── something to run ─────────────────────────────────────────────────────

    def run_something(self, request):
        from rp_agent.frame import discovered_tests, local
        from rp_agent.frame import swebench_pro_run as run
        args = local.settings()
        args.key = local.openrouter_key(args, writer=False)
        home = os.path.join(local.CHANGES, local.repo_name(self.top),
                            time.strftime("run-%Y%m%d-%H%M%S"))
        say = lambda line: console.print(line, markup=False)
        place = local.LocalPlace(self.top, home, self.guard_for(request), say)
        root, tree = discovered_tests.repo_layout(self.top)
        saved = run.load(os.path.join(local.TESTS, place.name, "test_setup.json")) or {}
        tests = "\n".join(f"- {r['what']}: {r['command']}"
                          for r in saved.get("runners") or [])
        with console.status("the test model names the commands…"):
            got, use = discovered_tests.ask_reader(
                args, os.path.join(home, "commands"),
                RUN_ASK.format(request=request, root=root, tree=tree,
                               machine=place.machine,
                               tests=RUN_TESTS.format(commands=tests) if tests else ""),
                RUN_SYSTEM)
        self.cost += use.get("cost") or 0
        self.n_calls += 1
        if use.get("error"):
            raise RuntimeError("the call of the test model failed: " + use["error"])
        commands = [c for c in ((got or {}).get("commands") or [])
                    if isinstance(c, str) and c.strip()]
        if not commands:
            end = str((got or {}).get("say") or "").strip() or (
                "The test model named no command for this.")
            console.print(end, markup=False)
            self.said("assistant", end, way="run", commands=[])
            return
        runs = []
        for n, command in enumerate(commands):
            console.print(f"[bold]$ {command}[/bold]", markup=True, highlight=False)
            res = place.run(command)
            console.print(res["output"], markup=False)
            console.print(f"[dim]exit code {res['returncode']}[/dim]")
            runs.append((command, res["returncode"], res["output"]))
            if res["returncode"] == 126 and res["output"].startswith(local.NOT_RUN):
                rest = commands[n + 1:]
                if rest:
                    console.print(f"[yellow]{len(rest)} command(s) after it "
                                  "were not run.[/yellow]")
                break
        run.write(os.path.join(home, "runs.json"), json.dumps(runs, indent=1))
        with console.status("the test model reads what they printed…"):
            class Model:
                model = args.test_model
                provider = getattr(args, "test_provider", "")
                api = getattr(args, "test_api", "")
                api_key = getattr(args, "test_api_key", "")
                temperature = getattr(args, "test_temperature", 0.2)
            text, use = run.ask_writer(
                args.key, Model,
                [{"role": "system", "content": TELL_SYSTEM},
                 {"role": "user", "content": TELL_ASK.format(
                     request=request, runs="\n\n".join(
                         f"$ {c}\nexit code: {e}\n{o}" for c, e, o in runs))}],
                os.path.join(home, "tell_thinking.txt"), args.test_reasoning,
                None if Model.provider else
                args.test_limit or discovered_tests.model_limit(args.test_model))
        self.cost += use.get("cost") or 0
        self.n_calls += 1
        console.print()
        console.print(text, markup=False)
        unpriced = self.unpriced(local.price_not_known(args, writer=False))
        if unpriced:
            console.print(f"[dim]cost{unpriced}[/dim]")
        self.said("assistant", text, way="run", commands=[c for c, _, _ in runs],
                  record=home)
