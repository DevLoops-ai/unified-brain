#!/usr/bin/env python3
"""SWE-bench Pro V2 with rogue-protector as the evidence engine.

For each task:
  1. the repository is copied out of the task's Docker image to a folder,
  2. the folder is chosen in the service (as the QA tab does) and the task
     text is sent to /api/retrieve: the engine gathers the evidence,
  3. ONE writer call turns task text + evidence into edits (turn 1),
  4. the edits are applied; `git diff` makes the patch,
  5. two checks: did every edit apply, do the changed Python files parse.
     If a check fails: ONE repair call with the errors (turn 2),
  6. when all patches are made, the benchmark's own tests judge each one
     in a fresh container, several containers at a time.

The hidden tests are never shown to the writer.

Everything is saved per task in the work folder; a second run continues
where the first stopped.

Run (the service must be running):
    python3 swebench_pro_run.py --per-repo 1
"""
import argparse
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
import urllib.parse
import urllib.request

REPOS = ["ansible__ansible", "internetarchive__openlibrary",
         "qutebrowser__qutebrowser",            # Python
         "NodeBB__NodeBB", "element-hq__element-web",
         "protonmail__webclients", "tutao__tutanota"]   # JavaScript / TypeScript
SEED = 20261210                                 # fixed: the same tasks every run
IMAGE = "ghcr.io/scaleapi/swe-bench_pro-v2:"
MODEL = "deepseek/deepseek-v4.1-flash"
SETTINGS = os.path.expanduser("~/.rogue-protector/settings.json")

SYSTEM = """You change code in a repository to carry out a task.

You get the task and pieces of code from the repository. The pieces were \
gathered for this task by a search engine; you cannot ask for more.

Answer with edits only, in this exact form, one block per change:

FILE: path/from/repository/root.py
<<<<<<< SEARCH
the exact lines to replace, copied character for character from the file
=======
the new lines
>>>>>>> REPLACE

Rules:
- The SEARCH text must be found exactly once in the file. Copy it from the \
code you were given, with its indentation. Include enough lines to make it \
unique.
- To make a new file, give its path and leave SEARCH empty.
- Several blocks may name the same file.
- Change source code only. Do not write or change tests.
- No text outside the blocks."""

# Either a "FILE: path" line, or one block. A block with no FILE line of its
# own belongs to the file named last.
PIECE = re.compile(
    r"^FILE:[ \t]*`?([^\n`]+?)`?[ \t]*$|^<<<<<<< SEARCH\n(.*?)^>>>>>>> REPLACE",
    re.S | re.M)
SEPARATOR = re.compile(r"^=======[ \t]*$\n?", re.M)


def read_blocks(answer):
    """The edit blocks of an answer: (path, search, new, separators).
    A block must hold exactly one separator line (=======). With none or
    with several it cannot be read with certainty: search and new are None."""
    out, path = [], ""
    for m in PIECE.finditer(answer):
        if m.group(1) is not None:
            path = m.group(1).strip()
            continue
        parts = SEPARATOR.split(m.group(2))
        if len(parts) != 2:
            out.append((path, None, None, len(parts) - 1))
            continue
        search, new = (p[:-1] if p.endswith("\n") else p for p in parts)
        out.append((path, search, new, 1))
    return out


def read_differently_before(answer):
    """True when the earlier versions of this script read the answer in
    another way than now: a block with several separators was applied, or a
    block with no FILE line of its own was left out."""
    written = len(re.findall(r"^<<<<<<< SEARCH$", answer, re.M))
    led = len(re.findall(r"^FILE:[^\n]*\n<<<<<<< SEARCH$", answer, re.M))
    return written != led or has_unreadable_block(answer)


def has_unreadable_block(answer):
    return any(search is None for _, search, _, _ in read_blocks(answer))


def sh(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def load(path, default=None):
    return json.loads(read(path)) if os.path.exists(path) else default


# ── which tasks ───────────────────────────────────────────────────────────────

def pick_tasks(bench, per_repo, only=""):
    """The tasks of a run. Each repository's tasks are put in one fixed
    order (the seed), and the first `per_repo` of them are taken; None takes
    them all. So a small run is always the start of a larger one.
    `only`: keep the repositories whose name contains this text."""
    tasks_dir = os.path.join(bench, "v2", "tasks")
    names = sorted(os.listdir(tasks_dir))
    out = []
    for repo in REPOS:
        if only.lower() not in repo.lower():
            continue
        mine = [n for n in names if n.startswith("instance_" + repo + "-")]
        random.Random(SEED).shuffle(mine)
        out += mine if per_repo is None else mine[:per_repo]
    return out


def task_text(bench, task):
    return read(os.path.join(bench, "v2", "tasks", task, "instruction.md"))


def pr_description(text):
    m = re.search(r"<pr_description>\n?(.*?)\n?</pr_description>", text, re.S)
    return m.group(1) if m else text


# ── the repository, copied out of the image ───────────────────────────────────

EXPORT = ("cd /app 2>/dev/null || cd /testbed; "
          "git -c core.quotepath=false ls-files > /tmp/.rp_all; "
          "while IFS= read -r f; do "
          "if [ -e \"$f\" ] || [ -L \"$f\" ]; then printf '%s\\n' \"$f\"; fi; "
          "done < /tmp/.rp_all > /tmp/.rp_keep; "
          "tar -cf - -T /tmp/.rp_keep")


def export_command(task):
    """The command that writes the repository's own files (the ones git
    tracks) of the task's image to its output, as one tar stream."""
    return ["docker", "run", "--rm", "--platform", "linux/amd64",
            "--entrypoint", "bash", IMAGE + task, "-c", EXPORT]


def copy_whole_folder(task, tmp):
    """The earlier way: the whole folder of the image, history and installed
    libraries included. Slow on large repositories; used when the copy of
    the tracked files fails."""
    made = sh(["docker", "create", "--platform", "linux/amd64", IMAGE + task])
    if made.returncode != 0:
        raise RuntimeError("docker create failed: " + made.stderr[-2000:])
    cid = made.stdout.strip().splitlines()[-1]
    try:
        shutil.rmtree(tmp, ignore_errors=True)
        got = sh(["docker", "cp", f"{cid}:/app", tmp])
        if got.returncode != 0:
            got = sh(["docker", "cp", f"{cid}:/testbed", tmp])
        if got.returncode != 0:
            raise RuntimeError("docker cp failed: " + got.stderr[-2000:])
    finally:
        sh(["docker", "rm", "-f", cid])


def copy_repo(task, dest):
    """A copy of the task's repository at its starting commit, as a git
    repository. Only the files git tracks are taken: installed libraries,
    build output and the history stay in the image. The engine lists a
    repository's files through git, so it reads the same files either way."""
    if os.path.isdir(os.path.join(dest, ".git")):
        return
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    tmp = dest + ".part"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    errfile = os.path.join(os.path.dirname(dest), "copy_docker.log")
    with open(errfile, "wb") as ef:
        out = subprocess.Popen(export_command(task), stdout=subprocess.PIPE, stderr=ef)
        unpack = subprocess.run(["tar", "-xf", "-", "-C", tmp], stdin=out.stdout,
                                capture_output=True)
        out.stdout.close()
        out.wait()
    notes = unpack.stderr.decode("utf-8", errors="replace")
    write(os.path.join(os.path.dirname(dest), "copy_unpack.log"),
          f"docker exit {out.returncode}, unpack exit {unpack.returncode}\n{notes}")
    if out.returncode != 0 or not os.listdir(tmp):
        # The stream did not come through whole: take the whole folder.
        print(f"  (copy of the tracked files failed, docker exit "
              f"{out.returncode}: {notes.strip()[-300:]} — copying the whole "
              "folder instead)", flush=True)
        copy_whole_folder(task, tmp)
        if os.path.isdir(os.path.join(tmp, ".git")):
            os.rename(tmp, dest)
            return
    elif unpack.returncode != 0:
        # The stream came through; some single files could not be written
        # on this disk (for example two names that differ only in case).
        print(f"  (copy finished with notes on single files, see "
              f"copy_unpack.log: {notes.strip()[-200:]})", flush=True)
    git = ["git", "-C", tmp, "-c", "user.name=runner", "-c", "user.email=runner@local",
           "-c", "core.autocrlf=false", "-c", "core.fileMode=false"]
    for step in (["init", "-q"], ["add", "-A", "-f"], ["commit", "-q", "-m", "base"]):
        r = sh(git + step)
        if r.returncode != 0:
            raise RuntimeError("git " + step[0] + " failed on the copy: " + r.stderr[-2000:])
    os.rename(tmp, dest)


# ── the engine ────────────────────────────────────────────────────────────────

def post(url, body=None, timeout=3600):
    data = json.dumps(body).encode() if body is not None else b""
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def wait_for_service(base):
    """Waits until the service answers, so that a restart of the app loses no task."""
    told = False
    while True:
        try:
            urllib.request.urlopen(f"{base}/api/qa/repo", timeout=10).read()
            return
        except urllib.error.HTTPError:
            return
        except Exception:
            if not told:
                print("  the service does not answer: waiting (restart the app)…", flush=True)
                told = True
            time.sleep(30)


def gather(base, repo, question):
    wait_for_service(base)
    got = post(f"{base}/api/qa/repo?folder={urllib.parse.quote(repo)}")
    if got.get("error"):
        raise RuntimeError("the service did not take the folder: " + got["error"])
    t0 = time.time()
    res = post(f"{base}/api/retrieve", {"question": question})
    res["secs"] = round(time.time() - t0, 1)
    return res


def evidence_text(repo, res):
    """The evidence as the writer sees it. Also counts the pieces whose text
    is not found as it is in the file (the cutter can add words)."""
    parts, not_exact = [], 0
    for e in res["evidence"]:
        code = e.get("code") or ""
        path = os.path.join(repo, e.get("file") or "")
        if code.strip() and os.path.isfile(path) and code.strip() not in read(path):
            not_exact += 1
        head = f"### {e.get('file')}"
        if e.get("symbol"):
            head += f" — {e['symbol']}"
        if e.get("line"):
            head += f" (starts at line {e['line']})"
        parts.append(f"{head}\n```\n{code}\n```")
    text = "\n\n".join(parts)
    if res.get("leads"):
        text += ("\n\n### Places reached but not read\nThe engine reached "
                 "these places but did not read them. They are not evidence.\n"
                 + "\n".join(f"- {l['file']} `{l['symbol']}`" for l in res["leads"]))
    return text, not_exact


# ── the writer ────────────────────────────────────────────────────────────────

def writer_key():
    key = os.environ.get("OPENROUTER_API_KEY") or (load(SETTINGS, {}) or {}).get("openrouter_key")
    if not key:
        sys.exit("No OpenRouter key: none in the app's settings and "
                 "OPENROUTER_API_KEY is not set.")
    return key


def plain_messages(messages):
    """The same messages for an API other than OpenRouter: each message's
    text as one plain string, word for word. The marks that tell OpenRouter
    which part a provider should keep in its cache are left out: they are
    OpenRouter's, and another API may refuse a request that has them."""
    out = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, list) and all(
                isinstance(b, dict) and b.get("type") == "text" for b in content):
            content = "".join(b.get("text") or "" for b in content)
        out.append({**m, "content": content})
    return out


def ask_litellm(args, messages, thinking_file, effort, limit):
    """One call through the LiteLLM library: for a provider that the app's
    Settings (Custom) name and LiteLLM knows by that name (anthropic,
    ollama, perplexity, …), in that provider's own format. It returns what
    ask_writer returns.
    The cost comes from LiteLLM's own price table; for a model it has no
    price for, the cost is None: not known."""
    import litellm
    provider = args.provider
    name = args.model if args.model.startswith(provider + "/") else f"{provider}/{args.model}"
    try:                      # does this model take the marks for its cache?
        marks = bool(litellm.utils.supports_prompt_caching(model=name))
    except Exception:
        marks = False
    send = {"model": name, "stream": True,
            "messages": messages if marks else plain_messages(messages),
            "stream_options": {"include_usage": True},
            "timeout": 3600, "num_retries": 0}
    if getattr(args, "api_key", ""):
        send["api_key"] = args.api_key
    if getattr(args, "api", ""):
        send["api_base"] = args.api
    temperature = getattr(args, "temperature", 0.2)
    if temperature is not None:
        send["temperature"] = temperature
    if limit is not None:
        send["max_tokens"] = limit
    if effort:
        # The level was written in Settings for this model. Where LiteLLM
        # knows how this model takes a level, it turns it into the provider's
        # own form. Where it does not, it is told to send the level as it is.
        send["reasoning_effort"] = effort
        try:
            known = "reasoning_effort" in (litellm.get_supported_openai_params(model=name) or [])
        except Exception:
            known = False
        if not known:
            send["allowed_openai_params"] = ["reasoning_effort"]
    t0, text, thinking, chunks, finish = time.time(), [], [], [], None
    try:
        for chunk in litellm.completion(**send):
            chunks.append(chunk)
            for c in getattr(chunk, "choices", None) or []:
                delta = getattr(c, "delta", None)
                if getattr(delta, "content", None):
                    text.append(delta.content)
                if getattr(delta, "reasoning_content", None):
                    thinking.append(delta.reasoning_content)
                finish = getattr(c, "finish_reason", None) or finish
    except Exception as e:
        code = getattr(e, "status_code", None)
        said = str(e)
        if getattr(args, "api_key", ""):
            said = said.replace(args.api_key, "(the key)")
        raise RuntimeError(
            f"the writer's call was refused ({code}): {said}" if code
            else f"the writer's call failed ({type(e).__name__}): {said}")
    write(thinking_file, "".join(thinking))
    usage, cost = {}, None
    try:
        whole = litellm.stream_chunk_builder(chunks, messages=send["messages"])
        u = getattr(whole, "usage", None)
        usage = u.model_dump() if hasattr(u, "model_dump") else dict(u or {})
        try:
            cost = litellm.completion_cost(completion_response=whole, model=name)
        except Exception:
            cost = None               # LiteLLM has no price for this model
    except Exception:
        pass                          # no token counts came back
    details = usage.get("completion_tokens_details") or {}
    cache = usage.get("prompt_tokens_details") or {}
    return "".join(text), {"secs": round(time.time() - t0, 1),
                           "input": usage.get("prompt_tokens"),
                           "cached_tokens": cache.get("cached_tokens"),
                           "cache_write_tokens": usage.get("cache_creation_input_tokens"),
                           "output": usage.get("completion_tokens"),
                           "thinking_tokens": details.get("reasoning_tokens"),
                           "finish": finish, "effort": effort,
                           "cost": cost}


def ask_writer(key, args, messages, thinking_file, effort, limit):
    """One writer call. The writer's thinking is saved to thinking_file.
    `limit` is the token limit of the call: thinking and answer share it.
    None: no limit is sent, and the provider's own holds.
    Where the call goes is in args.provider (the app's Settings):
    - "" : OpenRouter, as in the benchmark runs.
    - "own": the address args.api, in the OpenAI chat format, with
      args.api_key. Such an API sends no price, so the cost is None.
    - any other name: that provider, through LiteLLM (ask_litellm).
    For the last two, args.temperature is the temperature of the call (the
    Settings'; not there: 0.2, the frame's own; None: none is sent, for a
    model that takes no temperature)."""
    if getattr(args, "provider", "") not in ("", "own"):
        return ask_litellm(args, messages, thinking_file, effort, limit)
    body = {"model": args.model, "messages": messages, "temperature": 0.2,
            "max_tokens": limit, "reasoning": {"effort": effort},
            "stream": True, "usage": {"include": True}}
    if limit is None:
        del body["max_tokens"]
    if not effort:                    # a model with no reasoning levels
        del body["reasoning"]
    url = "https://openrouter.ai/api/v1/chat/completions"
    api = (getattr(args, "api", "") or "").rstrip("/")
    if api:
        url = api if api.endswith("/chat/completions") else api + "/chat/completions"
        key = getattr(args, "api_key", "") or ""
        body = {"model": args.model, "messages": plain_messages(messages),
                "stream": True, "stream_options": {"include_usage": True}}
        temperature = getattr(args, "temperature", 0.2)
        if temperature is not None:
            body["temperature"] = temperature
        if limit is not None:
            body["max_tokens"] = limit
        if effort:
            body["reasoning_effort"] = effort
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST", headers=headers)
    t0, text, usage, thinking, finish = time.time(), [], {}, [], None
    try:
        r = urllib.request.urlopen(req, timeout=3600)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"the writer's call was refused ({e.code}): "
                           + e.read().decode("utf-8", errors="replace"))
    with r:
        for raw in r:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            chunk = json.loads(data)
            if chunk.get("error"):
                raise RuntimeError("writer error: " + json.dumps(chunk["error"]))
            for c in chunk.get("choices") or []:
                delta = c.get("delta") or {}
                if delta.get("content"):
                    text.append(delta["content"])
                if delta.get("reasoning"):
                    thinking.append(delta["reasoning"])
                elif api and delta.get("reasoning_content"):
                    thinking.append(delta["reasoning_content"])
                finish = c.get("finish_reason") or finish
            if chunk.get("usage"):
                usage = chunk["usage"]
    write(thinking_file, "".join(thinking))
    details = usage.get("completion_tokens_details") or {}
    cache = usage.get("prompt_tokens_details") or {}
    return "".join(text), {"secs": round(time.time() - t0, 1),
                           "input": usage.get("prompt_tokens"),
                           "cached_tokens": cache.get("cached_tokens"),
                           "cache_write_tokens": cache.get("cache_write_tokens"),
                           "output": usage.get("completion_tokens"),
                           "thinking_tokens": details.get("reasoning_tokens"),
                           "finish": finish, "effort": effort,
                           "cost": usage.get("cost")}


def writer_answer(key, args, messages, base):
    """The writer's answer to `messages`.
    Reasoning off: one call. Reasoning on: one thinking call under
    --think-limit; if the thinking uses the whole limit and no answer comes,
    one more call with reasoning off (the hidden tests play no part in this).
    The record of the call that gave the answer is returned; the thinking
    call that gave none is kept inside it as "thinking_call_without_answer"."""
    # The limit of a call without thinking: 120000 for the benchmark's
    # writer; another writer's own maximum (local.settings).
    plain = getattr(args, "plain_limit", 120000)
    if args.reasoning == "none":
        return ask_writer(key, args, messages, base + "_thinking.txt", "none", plain)
    answer, use = ask_writer(key, args, messages, base + "_thinking.txt",
                             args.reasoning, args.think_limit)
    if use.get("finish") == "length" and not answer.strip():
        print("  the thinking used the whole limit: answering without thinking…",
              flush=True)
        answer, use2 = ask_writer(key, args, messages,
                                  base + "_fallback_thinking.txt", "none", plain)
        use2["thinking_call_without_answer"] = use
        return answer, use2
    return answer, use


# ── edits ─────────────────────────────────────────────────────────────────────

def apply_edits(repo, answer, touched, created):
    """Applies every block it can. Returns (applied, errors)."""
    blocks = read_blocks(answer)
    if not blocks:
        return 0, [{"file": "", "error": "No edit block was found in the answer."}]
    applied, errors = 0, []
    root = os.path.realpath(repo)
    for path, search, new, separators in blocks:
        if not path:
            errors.append({"file": "", "error": "A block has no FILE line "
                           "before it. It was not applied."})
            continue
        if search is None:
            errors.append({"file": path, "error":
                           f"A block for this file has {separators} separator "
                           "lines (=======). A block must have exactly one, "
                           "between the SEARCH text and the new text. The "
                           "block was not applied. Write it again."})
            continue
        full = os.path.realpath(os.path.join(root, path))
        if not full.startswith(root + os.sep):
            errors.append({"file": path, "error": "The path is outside the repository."})
            continue
        if not search.strip():
            if os.path.exists(full):
                errors.append({"file": path, "error":
                               "SEARCH is empty but the file exists. Give the "
                               "lines to replace."})
                continue
            write(full, new if new.endswith("\n") else new + "\n")
            created.add(path)
        else:
            if not os.path.isfile(full):
                errors.append({"file": path, "error": "This file does not exist."})
                continue
            text = read(full)
            n = text.count(search)
            if n != 1:
                errors.append({"file": path, "search": search, "error":
                               "The SEARCH text was not found in the file."
                               if n == 0 else
                               f"The SEARCH text is found {n} times in the "
                               "file. Include more lines so it is found once."})
                continue
            write(full, text.replace(search, new, 1))
        touched.add(path)
        applied += 1
    return applied, errors


def syntax_errors(task, repo, touched):
    """Python files that no longer parse, checked with the task's own Python."""
    files = sorted(p for p in touched if p.endswith(".py")
                   and os.path.isfile(os.path.join(repo, p)))
    if not files:
        return []
    code = ("import ast,sys\n"
            "for f in sys.argv[1:]:\n"
            "    try: ast.parse(open('/check/'+f, encoding='utf-8').read(), f)\n"
            "    except SyntaxError as e: print(f'{f}\\t{e.lineno}\\t{e.msg}')\n")
    r = sh(["docker", "run", "--rm", "--platform", "linux/amd64",
            "--entrypoint", "python", "-v", f"{os.path.realpath(repo)}:/check:ro",
            IMAGE + task, "-c", code] + files)
    out = []
    for line in r.stdout.splitlines():
        p = line.split("\t")
        if len(p) == 3:
            out.append({"file": p[0], "error": f"Syntax error at line {p[1]}: {p[2]}"})
    return out


def make_patch(repo, touched, created):
    if not touched:
        return ""
    if created:
        sh(["git", "-C", repo, "add", "-N", "--"] + sorted(created))
    r = sh(["git", "-C", repo, "-c", "core.fileMode=false", "diff", "HEAD", "--"]
           + sorted(touched))
    return r.stdout


def reset_repo(repo, state):
    for p in state.get("created", []):
        sh(["git", "-C", repo, "rm", "-f", "--cached", "--", p])
        full = os.path.join(repo, p)
        if os.path.isfile(full):
            os.remove(full)
    if state.get("touched"):
        sh(["git", "-C", repo, "checkout", "HEAD", "--"]
           + [p for p in state["touched"] if p not in state.get("created", [])])


def repair_message(repo, errors):
    files = sorted({e["file"] for e in errors if e["file"]})
    lines = ["Your edits were applied where possible. These problems remain:"]
    for e in errors:
        lines.append(f"\n- {e['file'] or '(answer)'}: {e['error']}")
        if e.get("search"):
            lines.append("  The SEARCH text you gave:\n```\n" + e["search"] + "\n```")
    for p in files:
        full = os.path.join(repo, p)
        if os.path.isfile(full):
            lines.append(f"\nThe file `{p}` as it is now:\n```\n{read(full)}\n```")
    lines.append("\nAnswer with edit blocks, in the same form, that fix these "
                 "problems. The edits that applied are already in the files: "
                 "do not repeat them.")
    return "\n".join(lines)


# ── the judge: the benchmark's own tests ──────────────────────────────────────

def verifier_timeout(bench, task):
    toml = read(os.path.join(bench, "v2", "tasks", task, "task.toml"))
    m = re.search(r"\[verifier\][^\[]*?timeout_sec\s*=\s*([0-9.]+)", toml, re.S)
    return float(m.group(1)) if m else 3000.0


def judge(bench, task, patch_file, log_file):
    """Fresh container, the patch applied the way the benchmark's own
    re-grader does it, then the benchmark's test script."""
    if not read(patch_file).strip():
        write(log_file, "empty patch: not run")
        return {"result": "FAILED", "secs": 0, "note": "empty patch"}
    tests = os.path.realpath(os.path.join(bench, "v2", "tasks", task, "tests"))
    name = "sbp-" + uuid.uuid4().hex[:12]
    cmd = ("cd /app 2>/dev/null || cd /testbed; "
           "git apply --verbose /tmp/replay.patch || "
           "git apply --3way /tmp/replay.patch || "
           "patch --fuzz=3 -p1 -i /tmp/replay.patch; "
           "bash /tests/test.sh")
    t0 = time.time()
    try:
        r = sh(["docker", "run", "--rm", "--name", name, "--platform", "linux/amd64",
                "--entrypoint", "bash", "-v", f"{tests}:/tests:ro",
                "-v", f"{os.path.realpath(patch_file)}:/tmp/replay.patch:ro",
                IMAGE + task, "-c", cmd], timeout=verifier_timeout(bench, task))
        out = r.stdout + "\n--- stderr ---\n" + r.stderr
    except subprocess.TimeoutExpired:
        sh(["docker", "kill", name])
        write(log_file, "timeout")
        return {"result": "TIMEOUT", "secs": round(time.time() - t0, 1)}
    write(log_file, out)
    found = re.findall(r"^RESULT: (PASSED|FAILED)", r.stdout, re.M)
    return {"result": found[-1] if found else "ERROR",
            "secs": round(time.time() - t0, 1)}


# ── one task ──────────────────────────────────────────────────────────────────

def make_task_patches(args, key, task):
    """Steps 1 to 5 for one task: repository, evidence, writer, patches."""
    home = os.path.join(args.work, task)
    repo = os.path.join(home, "repo")
    state_file = os.path.join(home, "state.json")
    state = load(state_file, {}) or {}

    def save():
        write(state_file, json.dumps(state, indent=1))

    text = task_text(args.bench, task)
    ev_file = os.path.join(home, "evidence.json")

    need_repo = "turn1" not in state or not os.path.exists(ev_file)
    if need_repo and not os.path.isdir(os.path.join(repo, ".git")):
        print("  copying the repository out of the image…", flush=True)
        t0 = time.time()
        copy_repo(task, repo)
        state["repo"] = {"secs": round(time.time() - t0, 1)}
        save()

    if not os.path.exists(ev_file):
        print("  gathering evidence…", flush=True)
        res = gather(args.url, repo, pr_description(text))
        write(ev_file, json.dumps(res, indent=1))
    res = load(ev_file)
    ev_text, not_exact = evidence_text(repo, res)
    if "evidence" not in state:
        state["evidence"] = {"secs": res.get("secs"), "pieces": len(res["evidence"]),
                           "chars": sum(len(e.get("code") or "") for e in res["evidence"]),
                           "not_exact": not_exact, "info": res.get("info")}
    save()

    if "turn1" not in state:
        reset_repo(repo, state)
        touched, created = set(), set()
        messages = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content":
                     f"{text}\n\n## Code from the repository\n\n{ev_text}"}]
        if state.get("reuse_turn1"):
            # The first answer is kept as it was; only the way its blocks
            # are read has changed.
            print("  first answer kept, read again…", flush=True)
            answer, use = read(os.path.join(home, "turn1_answer.txt")), state["reuse_turn1"]
        else:
            print("  writer, turn 1…", flush=True)
            answer, use = writer_answer(key, args, messages,
                                        os.path.join(home, "turn1"))
            write(os.path.join(home, "turn1_answer.txt"), answer)
        applied, errors = apply_edits(repo, answer, touched, created)
        errors += syntax_errors(task, repo, touched)
        write(os.path.join(home, "turn1.patch"), make_patch(repo, touched, created))
        state.update({"touched": sorted(touched), "created": sorted(created)})
        state["turn1"] = {"writer": use, "applied": applied, "errors": errors}
        save()

        if errors:
            print(f"  {len(errors)} problem(s): writer, turn 2…", flush=True)
            messages += [{"role": "assistant", "content": answer},
                         {"role": "user", "content": repair_message(repo, errors)}]
            answer2, use2 = writer_answer(key, args, messages,
                                          os.path.join(home, "turn2"))
            write(os.path.join(home, "turn2_answer.txt"), answer2)
            applied2, errors2 = apply_edits(repo, answer2, touched, created)
            errors2 += syntax_errors(task, repo, touched)
            write(os.path.join(home, "turn2.patch"), make_patch(repo, touched, created))
            state.update({"touched": sorted(touched), "created": sorted(created)})
            state["turn2"] = {"writer": use2, "applied": applied2, "errors": errors2}
            save()

    state["blocks_v2"] = state["blocks_v3"] = True
    save()
    if not args.keep_repos and os.path.isdir(repo):
        # The patches, the evidence and the answers are saved; the copy of
        # the repository is not needed any more.
        shutil.rmtree(repo, ignore_errors=True)
    return state


def redo_unreadable(args, tasks):
    """Tasks finished with an earlier version of the block reading: if a
    saved answer of the task was read in another way then than it is now
    (see read_differently_before), the task is done again from its saved
    first answer. The rule looks at the answers only, never at the verdicts."""
    n = 0
    for task in tasks:
        home = os.path.join(args.work, task)
        sf = os.path.join(home, "state.json")
        state = load(sf, {}) or {}
        if "turn1" not in state or state.get("blocks_v3"):
            continue
        bad = False
        for turn in ("turn1", "turn2"):
            f = os.path.join(home, f"{turn}_answer.txt")
            bad = bad or (os.path.exists(f) and read_differently_before(read(f)))
        if state.get("blocks_v2") and bad:
            # Already done again once for the separators: only a left-out
            # block is a reason to do it a second time.
            bad = False
            for turn in ("turn1", "turn2"):
                f = os.path.join(home, f"{turn}_answer.txt")
                if os.path.exists(f):
                    a = read(f)
                    bad = bad or (len(re.findall(r"^<<<<<<< SEARCH$", a, re.M))
                                  != len(re.findall(r"^FILE:[^\n]*\n<<<<<<< SEARCH$", a, re.M)))
        if bad:
            n += 1
            state["before_blocks_v3"] = {t: state.pop(t) for t in ("turn1", "turn2") if t in state}
            state["reuse_turn1"] = state["before_blocks_v3"]["turn1"]["writer"]
            state["touched"], state["created"] = [], []
            print(f"  to do again (its blocks were read differently before): {task[9:50]}", flush=True)
        else:
            state["blocks_v3"] = True
        write(sf, json.dumps(state, indent=1))
    if n:
        print(f"{n} task(s) will be done again from their saved first answer.", flush=True)


_state_lock = threading.Lock()


def judge_all(args, tasks):
    """Judges every patch that has no verdict yet, --judges containers at a
    time. With --rejudge: every patch again; the earlier verdict is kept as
    "judge_before" and each difference is printed."""
    jobs = []
    if args.drop_images:
        drop = lambda: [sh(["docker", "rmi", "-f", IMAGE + t]) for t in tasks]
    else:
        drop = lambda: None
    for task in tasks:
        state = load(os.path.join(args.work, task, "state.json"), {}) or {}
        for turn in ("turn1", "turn2"):
            if turn in state and (args.rejudge or "judge" not in state[turn]):
                jobs.append((task, turn))
    if not jobs:
        drop()
        return
    print(f"\nJudging {len(jobs)} patch(es), {args.judges} at a time "
          "(slow under emulation)…", flush=True)

    def one(job):
        task, turn = job
        home = os.path.join(args.work, task)
        got = judge(args.bench, task, os.path.join(home, f"{turn}.patch"),
                    os.path.join(home, f"{turn}_judge.log"))
        with _state_lock:
            sf = os.path.join(home, "state.json")
            state = load(sf)
            before = state[turn].get("judge")
            if args.rejudge and before:
                state[turn]["judge_before"] = before
            state[turn]["judge"] = got
            write(sf, json.dumps(state, indent=1))
            note = ""
            if args.rejudge and before and before["result"] != got["result"]:
                note = f"   <-- DIFFERENT: was {before['result']}"
            print(f"  {task[9:45]} {turn}: {got['result']} "
                  f"({got['secs']}s){note}", flush=True)

    with ThreadPoolExecutor(max_workers=args.judges) as pool:
        list(pool.map(one, jobs))
    drop()


def summary(args, tasks):
    rows, n1, n2, done, fallbacks = [], 0, 0, 0, 0
    for t in tasks:
        s = load(os.path.join(args.work, t, "state.json"), {}) or {}
        r1 = ((s.get("turn1") or {}).get("judge") or {}).get("result")
        r2 = ((s.get("turn2") or {}).get("judge") or {}).get("result") if "turn2" in s else r1
        if r1:
            done += 1
            n1 += r1 == "PASSED"
            n2 += r2 == "PASSED"
        fallbacks += sum(1 for turn in ("turn1", "turn2") if "thinking_call_without_answer"
                         in ((s.get(turn) or {}).get("writer") or {}))
        rows.append({"task": t, "evidence": s.get("evidence"),
                     "turn1": s.get("turn1"), "turn2": s.get("turn2"),
                     "after_turn1": r1, "final": r2})
    out = {"tasks": len(tasks), "judged": done, "passed_after_turn1": n1,
           "passed_final": n2, "model": args.model,
           "reasoning": args.reasoning,
           "think_limit": args.think_limit,
           "answers_without_thinking_after_the_limit": fallbacks, "seed": SEED, "rows": rows}
    write(os.path.join(args.work, "summary.json"), json.dumps(out, indent=1))
    print(f"\nJudged {done} of {len(tasks)} tasks. Passed after turn 1: {n1}. "
          f"Passed after turn 2: {n2}.")
    if args.reasoning != "none":
        print(f"Writer calls where the thinking used the whole limit: {fallbacks}.")
    print("Saved: " + os.path.join(args.work, "summary.json"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-repo", type=int, default=1,
                    help="tasks from each repository")
    ap.add_argument("--all", action="store_true",
                    help="every task of each repository (not --per-repo)")
    ap.add_argument("--only", default="",
                    help="only the repositories whose name contains this "
                         "text, for example: --only ansible")
    ap.add_argument("--batch", type=int, default=20,
                    help="tasks written and then judged together, before "
                         "the next ones start")
    ap.add_argument("--keep-repos", action="store_true",
                    help="keep each task's copy of the repository on disk")
    ap.add_argument("--drop-images", action="store_true",
                    help="remove each task's Docker image once it is judged")
    ap.add_argument("--bench", default=os.path.expanduser("~/SWE-bench_Pro-os"))
    ap.add_argument("--work", default=os.path.expanduser("~/swebench-pro-run"))
    ap.add_argument("--url", default="")
    ap.add_argument("--model", default=MODEL)
    ap.add_argument("--reasoning", default="high",
                    help="the writer's reasoning effort: high, medium or low")
    ap.add_argument("--think-limit", type=int, default=100000,
                    help="token limit of a thinking writer call (thinking "
                         "and answer share it)")
    ap.add_argument("--judges", type=int, default=4,
                    help="how many test containers run at the same time")
    ap.add_argument("--no-judge", action="store_true",
                    help="make the patches only; do not run the tests")
    ap.add_argument("--rejudge", action="store_true",
                    help="judge every patch again and print each verdict "
                         "that differs from the earlier one")
    args = ap.parse_args()
    if not args.url:
        port = (load(SETTINGS, {}) or {}).get("port") or 8000
        args.url = f"http://127.0.0.1:{port}"
    key = writer_key()
    tasks = pick_tasks(args.bench, None if args.all else args.per_repo, args.only)
    redo_unreadable(args, tasks)
    # In batches: the patches of a batch are written, then judged, then (with
    # --drop-images) its images are removed, so the disk never holds the
    # images of more than one batch.
    for start in range(0, len(tasks), args.batch):
        batch = tasks[start:start + args.batch]
        for i, task in enumerate(batch, start + 1):
            print(f"[{i}/{len(tasks)}] {task}", flush=True)
            try:
                make_task_patches(args, key, task)
            except Exception as e:                  # keep going; the next run retries
                print(f"  STOPPED on this task: {e}", flush=True)
        if not args.no_judge:
            judge_all(args, batch)
        summary(args, tasks)


if __name__ == "__main__":
    main()