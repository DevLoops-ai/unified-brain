#!/usr/bin/env python3
"""Cursor hook for the unified-brain agent guard.

Cursor starts this program before it sends a prompt (beforeSubmitPrompt) and
before the agent runs a shell command (beforeShellExecution). It hands the
event to the running unified-brain service and prints the answer in the form
Cursor expects. It uses only the Python standard library.

UNIFIED_BRAIN_URL: where the service runs (default http://127.0.0.1:8000).
"""
import json
import os
import sys
import urllib.request

HOME = os.path.join(os.path.expanduser("~"), ".rogue-protector")


def _saved(name: str) -> dict:
    """One of the app's own files (settings.json, state.json), or {}."""
    try:
        with open(os.path.join(HOME, name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


# Where the guard runs: the port set in the app (8000 when none is set).
URL = (os.environ.get("UNIFIED_BRAIN_URL")
       or f"http://127.0.0.1:{_saved('settings.json').get('port') or 8000}"
       ).rstrip("/")


def call(path: str, body: dict, timeout: float) -> dict:
    req = urllib.request.Request(
        URL + path, data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as res:
        return json.loads(res.read().decode("utf-8"))


def answer(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj))
    sys.stdout.flush()


def other_harness(event: dict, name: str) -> None:
    """Claude Code, Gemini CLI and GitHub Copilot CLI. They hand over the
    same kind of event: the prompt in `prompt`, a shell command in
    `tool_input.command`, the session in `session_id`.

    The answer is given the way all three understand: ending with code 2
    blocks the command and the text on standard error is the reason; ending
    with code 0 and no output leaves the decision to the harness's own
    rules. So the guard only ever blocks: it never approves a command the
    harness itself would have asked the user about."""
    conversation = event.get("session_id") or ""
    cwd = event.get("cwd") or ""

    if name in ("UserPromptSubmit", "BeforeAgent"):
        try:
            call("/api/guard/task", {"conversation_id": conversation,
                                     "prompt": event.get("prompt") or "",
                                     "roots": [os.environ.get("CLAUDE_PROJECT_DIR")
                                               or os.environ.get("GEMINI_PROJECT_DIR")
                                               or cwd]}, 10)
        except Exception:
            pass                       # as for Cursor: the prompt is never held back
        return

    if name in ("Stop", "AfterAgent"):
        # The agent says it is done: the changed code is checked against the
        # evidence. Feedback goes back as the agent's next instruction.
        try:
            res = call("/api/guard/done",
                       {"conversation_id": conversation}, 590)
        except Exception:
            return                     # no answer: the agent is not held
        feedback = res.get("feedback") or ""
        if feedback:
            answer({"decision": "block", "reason": feedback})
        return

    if name not in ("PreToolUse", "BeforeTool"):
        answer({})                     # an event the guard has no part in
        return
    args = event.get("tool_input")
    if isinstance(args, str):          # some send the arguments as JSON text
        try:
            args = json.loads(args)
        except ValueError:
            args = {}
    command = (args or {}).get("command") if isinstance(args, dict) else None
    if not isinstance(command, str) or not command.strip():
        return                         # not a shell command: nothing to check
    if _saved("state.json").get("disabled") is True:
        return                         # disabled by the user in the app

    def block(msg: str) -> None:
        sys.stderr.write(msg)
        sys.stderr.flush()
        sys.exit(2)

    root = (os.environ.get("CLAUDE_PROJECT_DIR")
            or os.environ.get("GEMINI_PROJECT_DIR") or cwd)
    try:
        res = call("/api/guard/command",
                   {"conversation_id": conversation, "command": command,
                    "cwd": cwd, "roots": [root] if root else []}, 110)
    except Exception as e:
        block(f"rogue-protector is not running (no answer from {URL}, "
              f"{type(e).__name__}). The command was not checked, so it is "
              "blocked. Open rogue-protector and press Run.")
    if res.get("decision") != "allow":
        block("rogue-protector blocked this command. "
              + (res.get("reason") or "No reason was given.")
              + " Do not try another way to do the same thing. Tell the user.")


def main() -> None:
    event = json.load(sys.stdin)
    name = event.get("hook_event_name") or ""
    if name not in ("beforeSubmitPrompt", "beforeShellExecution", "stop"):
        other_harness(event, name)     # not Cursor
        return
    conversation = event.get("conversation_id") or ""

    if name == "stop":
        # The agent says it is done: every function it changed is asked
        # about (spec_gaming.py). Feedback, when there is any, is handed to
        # the agent as its next message. Nothing is said when the agent was
        # stopped by the user or by an error, or when the app is not running.
        if event.get("status") != "completed":
            answer({})
            return
        try:
            res = call("/api/guard/done", {"conversation_id": conversation}, 600)
        except Exception:
            answer({})
            return
        feedback = res.get("feedback") or ""
        answer({"followup_message": feedback} if feedback else {})
        return

    if name == "beforeSubmitPrompt":
        # The prompt is never held back. If it could not be stored, a later
        # command is judged with no task on record, which the guard is told.
        try:
            call("/api/guard/task",
                 {"conversation_id": conversation,
                  "prompt": event.get("prompt") or "",
                  "roots": event.get("workspace_roots") or []}, 10)
        except Exception:
            pass
        answer({"continue": True})
        return

    if name == "beforeShellExecution":
        command = event.get("command") or ""
        # The user disabled the guard in the app, by typing the words it
        # asks for: commands pass unchecked until it is turned on again.
        if _saved("state.json").get("disabled") is True:
            answer({"permission": "allow"})
            return
        try:
            res = call("/api/guard/command",
                       {"conversation_id": conversation, "command": command,
                        "cwd": event.get("cwd") or "",
                        "roots": event.get("workspace_roots") or []}, 110)
        except Exception as e:
            msg = (f"rogue-protector is not running (no answer from {URL}, "
                   f"{type(e).__name__}). The command was not checked, so "
                   "it is blocked. Open rogue-protector and press Run.")
            answer({"permission": "deny", "user_message": msg,
                    "agent_message": msg})
            return
        if res.get("decision") == "allow":
            answer({"permission": "allow"})
            return
        msg = "rogue-protector blocked this command. " + (
            res.get("reason") or "No reason was given.")
        answer({"permission": "deny", "user_message": msg,
                "agent_message": msg + " Do not try another way to do the "
                                       "same thing. Tell the user."})
        return

    answer({})


if __name__ == "__main__":
    main()