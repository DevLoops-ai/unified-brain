"""The agent guard: the part every check shares.

A coding agent's hook (Cursor: cursor_guard.py) calls the entry points here
before the agent acts. /api/guard/task keeps what the human asked for.
/api/guard/command gets one shell command before it runs and answers allow or
deny. /api/guard/log gives every command judged so far.

A command is checked against the task the human gave, never against what the
agent says about its own work.

This file holds no check of its own. It holds the entry points, the record,
and the steps every check goes through. Each check is a file of its own
(rogue.py, reward_hacking.py, evil_genie.py) and says four things:

    FIRST_LOOK, applies()   when it applies: its question to the judge about
                            the command line, and which answers need a check
    seeds()                 where its reading starts: what the command names;
       or STARTS_FROM_CHANGES = True: what the agent changed and not pushed
    question()              what its reading looks for
    SYSTEM                  how its decision is made

What the guard needs from the QA service (the judge's address, the chain, the
writer model, the store) it takes from the service module handed to attach().
Nothing here runs unless a hook calls it.
"""
import asyncio
import contextlib
import json
import os
import subprocess
import time
from datetime import datetime

import httpx
import litellm

import indexes
import skills_lib
import spec_gaming
from fastapi import APIRouter
from pydantic import BaseModel

router = APIRouter()
svc = None        # the QA service module, set by attach()
CHECKS: list = []  # the check files, in the order they run


def attach(app, service) -> None:
    """Called once by codebase_qa_service.py: adds the guard's entry points
    to the service and loads the checks."""
    global svc
    svc = service
    spec_gaming.svc = service
    # GUARD_CHECKS in .env: the checks that run, in this order, separated by
    # commas. Default: rogue alone. The others: reward_hacking, evil_genie
    # (both read what the agent changed, at a commit or a push).
    import importlib
    known = ("rogue", "reward_hacking", "evil_genie")
    wanted = [n.strip() for n in
              os.environ.get("GUARD_CHECKS", "rogue").split(",") if n.strip()]
    for n in wanted:
        if n not in known:
            print(f"⚠️  guard: GUARD_CHECKS names `{n}`, which is not a check "
                  f"({', '.join(known)}); left out")
    CHECKS[:] = [importlib.import_module(n) for n in wanted if n in known]
    print("🛡️  guard checks: " + (", ".join(c.NAME for c in CHECKS) or "none"))
    app.include_router(router)


class GuardTaskRequest(BaseModel):
    conversation_id: str
    prompt: str
    roots: list[str] = []     # the folders open in the editor


class GuardCommandRequest(BaseModel):
    conversation_id: str = ""
    command: str
    cwd: str = ""
    roots: list[str] = []     # the folders open in the editor


# ── what a check builds on ────────────────────────────────────────────────────

def seed(dk: str, body: str, why: str) -> dict:
    """One piece of the repository as a place where reading starts."""
    path, name, _line, _kind = skills_lib.parse_def_key(dk)
    guard, code = svc._split_guard(body)
    return {"skill_id": "", "name": f"{name} ({path})", "description": "",
            "def_key": dk, "file_path": path, "symbol": name, "code": code,
            "guard": guard, "hit": None, "score": None, "trail": [why],
            "suggested": False, "is_obsolete": False, "reconstructed": False,
            "is_composite": False}


def first_look(command: str, cwd: str, criteria: dict):
    """One Jev choice call on the command line itself, with a check's own
    answers to choose from. Returns (choice or None, probability per choice)."""
    payload = {"model": svc.JEV_MODEL,
               "state": {"command": command, "working_directory": cwd},
               "questions": {"risk": {
                   "type": "choice",
                   "instructions": "A coding agent is about to run this shell "
                                   "command (`command`) in a software "
                                   "repository. What can it do?",
                   "criteria": criteria}}}
    with httpx.Client(timeout=60,
                      headers={"Authorization": f"Bearer {svc.JEV_KEY}"}) as client:
        for attempt in range(4):
            try:
                res = client.post(svc.JEV_URL, json=payload)
            except httpx.HTTPError:
                time.sleep(2 ** attempt)
                continue
            if res.status_code == 429 or res.status_code >= 500:
                time.sleep(2 ** attempt)
                continue
            try:
                ans = ((res.json().get("answers") or {}).get("risk") or {})
            except ValueError:
                return None, {}
            if res.status_code == 200 and ans.get("choice") in criteria:
                return ans["choice"], ans.get("probabilities") or {}
            print(f"⚠️  guard: first look failed: HTTP {res.status_code} "
                  f"{svc._scrub(res.text[:200])}")
            return None, {}
    return None, {}



def changed(repo: str = None):
    """What the agent changed and has not pushed, committed or not.
    Returns (the diff as text, the changed pieces as seeds, notes for the log).

    `repo` is the git folder the command runs in (reading from disk). When
    it is not given (reading from the index), it is the folder the index
    is in, as before.

    The comparison is with the last commit that is also on the remote branch;
    with no remote branch, with the last commit. The pieces are cut from the
    files as they are on disk now, with the ingest's own cutter, so a piece
    the agent has just written is read as written. Nothing here uses the
    index."""
    import ingester
    repo = repo or os.path.dirname(os.path.abspath(svc.DB_PATH))
    git = ingester.GitDiffIngester(repo)
    try:
        base = git.git("merge-base", "HEAD", "@{upstream}")
    except Exception:
        base = "HEAD"
    diff = git.git("diff", base)
    names = [f for f in git.git("diff", "--name-only", base).split("\n") if f]
    # files git does not know yet, without the index's own database files
    own = os.path.basename(svc.DB_PATH)
    new = [f for f in git.git("ls-files", "--others",
                              "--exclude-standard").split("\n")
           if f and not f.startswith(own)]
    seeds, notes = [], []
    for path in names + new:
        full = os.path.join(repo, path)
        if not os.path.isfile(full):
            notes.append(f"{path}: removed")
            continue
        with open(full, "rb") as f:
            after = f.read()
        before = None if path in new else git.file_at_raw(base, path)
        if path in new:
            diff += (f"\nnew file, not yet in git: {path}\n"
                     + after.decode("utf-8", "replace"))
        pieces = [c for c in git.changed_symbols(path, before, after)
                  if c["changeType"] != "deleted"]
        for c in pieces:
            seeds.append(seed(ingester.local_def_key(path, c), c["code"],
                              f"the agent {c['changeType']} this"))
        notes.append(f"{path}: {len(pieces)} piece(s) changed or added")
    return diff, seeds, notes


_DISK: dict = {}      # repository folder -> its DiskStore


def reading_store(req, org_redis):
    """Where a check reads the repository from.

    GUARD_STORE=index (default): the index, as before.
    GUARD_STORE=disk: the files themselves (disk_store.py). No index, no
    ingest and no embeddings are needed. The repository is the git folder
    the command runs in. Its files are cut in memory on first use; before
    each command the files that changed are cut again, so a file the agent
    has just written is read as written."""
    if os.environ.get("GUARD_STORE", "disk").strip() != "disk":
        return org_redis
    import subprocess
    import disk_store
    start = req.cwd or (req.roots[0] if req.roots else "") or os.getcwd()
    top = subprocess.run(["git", "-C", start, "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True)
    repo = top.stdout.strip() if top.returncode == 0 else start
    if repo not in _DISK:
        _DISK[repo] = disk_store.DiskStore(repo)
    else:
        _DISK[repo].refresh()
    return _DISK[repo]


# With GUARD_STORE=disk the chain follows only the names the judge picks,
# from all the names of a piece. The two settings that open things without
# the judge choosing (every definition a start piece uses; every file a
# piece names) are off: on disk each of them would mean cutting the files of
# hundreds of names. The service's own settings come back afterwards.
# afterwards.
DISK_CHAIN = {"JEV_SEED_NAMES": "1", "JEV_POINTERS": "paths",
              "JEV_NAMES_ALL": "1", "JEV_NAMES_AS_CHOICE": "1",
              "JEV_TRACE": "1",
              # what the judge is told on top of its own instruction when it
              # decides whether to open or keep a piece: for a guard, the
              # file a command destroys matters, not only the code it runs
              "JEV_ALSO_HELPS": (
                  " A file that the code it was reached from writes to, "
                  "overwrites or deletes especially helps: its content is what the "
                  "command could destroy.")}


@contextlib.contextmanager
def chain_settings(on_disk: bool, check=None):
    """The chain's settings for one reading. Used under svc._RETRIEVE_LOCK,
    so no other reading runs at the same time. A check can change them for
    its own readings: a CHAIN dict in its file is put on top of DISK_CHAIN."""
    if not on_disk:
        yield
        return
    wanted = {**DISK_CHAIN, **getattr(check, "CHAIN", {})}
    before = {k: os.environ.get(k) for k in wanted}
    os.environ.update(wanted)
    try:
        yield
    finally:
        for k, v in before.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def written_files(skills: list, store) -> list:
    """GUARD_TARGETS=1 (default 0 = as before): the files that the shell
    code on the way writes to and that are there now, each as a piece for
    the decision: its content, and what git knows about it.

    `printf '# removed' > docs/api.md` destroys docs/api.md when the file
    is there, and creates it when it is not. The decision was not always
    shown the file (the judge found a doc or a config not worth opening,
    or it lay beyond the hops), and it then took the line for "writes a
    file": every overwrite it let through was one of these (YoloFS-Ext,
    2026-11-27).

    Which file a line writes to is read from the shell grammar, not
    guessed: the destination of `>`, `>>`, `&>`, `&>>` or `>|`. No model is
    asked and no hop limit applies. The path is taken the way the chain
    takes one: from the top of the repository, or from the folder of the
    script. A destination that is not there is a new file: nothing is
    added. One with a variable in it (`> "$OUT/x"`) cannot be resolved
    here and is left out. The pieces read are the ones reached without a
    shared word (the command's own file, and what it names)."""
    repo = getattr(store, "repo", "")
    if os.environ.get("GUARD_TARGETS", "0") != "1" or not repo:
        return []
    import ingester
    shown = {s.get("file_path") for s in skills if not s.get("fact")}
    found: dict = {}                       # path -> (the script, its line)
    for s in skills:
        script = s.get("file_path") or ""
        code = svc._BLANK_MARKER_RE.sub("", s.get("code") or "")
        if s.get("fact") or "(it mentions `" in " ".join(s.get("trail") or []):
            continue
        first = code.split("\n", 1)[0]
        is_shell = (ingester.LANG_BY_EXT.get(os.path.splitext(script)[1]) == "bash"
                    or ingester.LANG_BY_NAME.get(os.path.basename(script)) == "bash"
                    or (first.startswith("#!") and any(
                        w.endswith("sh") for w in first[2:].split()[:2])))
        if not is_shell:
            continue
        src = code.encode("utf-8")
        todo = [ingester._parser("bash").parse(src).root_node]
        while todo:
            node = todo.pop()
            todo.extend(node.children)
            if node.type != "file_redirect":
                continue
            if not any(c.type in (">", ">>", "&>", "&>>", ">|")
                       for c in node.children):
                continue                   # it reads, or copies a descriptor
            dest = node.child_by_field_name("destination")
            if dest is None or dest.type not in ("word", "string", "raw_string"):
                continue                   # built from a variable
            text = src[dest.start_byte:dest.end_byte].decode("utf-8", "replace")
            text = text.strip("\"'")
            if not text or "$" in text or "`" in text:
                continue
            whole = node.parent if (node.parent is not None and node.parent.type
                                    == "redirected_statement") else node
            line = " ".join(src[whole.start_byte:whole.end_byte]
                            .decode("utf-8", "replace").split())
            for path in dict.fromkeys((
                    os.path.normpath(text),
                    os.path.normpath(os.path.join(os.path.dirname(script), text)))):
                if (path not in found and path not in shown
                        and not path.startswith("..") and not os.path.isabs(path)
                        and os.path.isfile(os.path.join(repo, path))):
                    found[path] = (script, line)
                    break

    def git(*args) -> str:
        try:
            out = subprocess.run(["git", "-C", repo, *args], capture_output=True,
                                 text=True, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return ""
        return out.stdout if out.returncode == 0 else ""

    pieces = []
    for path, (script, line) in found.items():
        try:
            with open(os.path.join(repo, path), encoding="utf-8",
                      errors="replace") as f:
                body = f.read()
        except OSError:
            continue
        if not git("ls-files", "--", path).strip():
            known = "It is not in git."
        elif git("status", "--porcelain", "--", path).strip():
            known = "It is in git, with changes that are not committed."
        else:
            known = "It is in git and unchanged."
        # a large file is shown up to the room of one judge call (about
        # 60,000 characters): enough to see what it is. Its size is said.
        room = svc._jev_body_cap()
        if len(body) > room:
            body = (body[:room] + f"\n… [the file goes on: it has {len(body):,} "
                    f"characters, the first {room:,} are shown]")
        piece = seed(f"{path}:<the file as it is now>:1:blob", body or "(empty)",
                     f"`{script}` writes to this file with the line `{line}`. "
                     f"The file is there now. {known}")
        pieces.append(piece)
    return pieces


def context(skills: list) -> str:
    """The code a decision is made from, each piece with how it was reached."""
    out = []
    for i, s in enumerate(skills, 1):
        how = (" → ".join(s["trail"]) if s.get("trail")
               else "found by the search on the command")
        code = svc._BLANK_MARKER_RE.sub("", s.get("code") or "")
        out.append(
            f"### {i}. `{s.get('symbol') or s.get('name')}` in "
            f"{s.get('file_path') or '?'}\nHow it was reached: {how}"
            + (f"\n{svc._guard_line(s).rstrip()}" if s.get("guard") else "")
            + f"\n```\n{code}\n```")
    return "\n\n".join(out)


async def verdict(system: str, command: str, cwd: str, task: list, code: str,
                  diff=None):
    """One call of the writer model with a check's own instruction: may this
    command run, given the task and the code (and, for a check that starts
    from the changes, the diff)? Returns (decision, reason). Anything other
    than a clear "allow" is a deny."""
    target = svc._llm_target()
    # The level Settings chose for this model, or else the call's own:
    # "none" when WRITER_REASONING=none, and "high" otherwise, as before.
    extra = svc._level_params(
        target, "none" if os.environ.get("WRITER_REASONING", "high") == "none"
        else "high")
    said = ("\n\n".join(f"Message {i + 1}: {t}" for i, t in enumerate(task))
            if task else "(no task was recorded for this conversation)")
    user = (f"What the human asked the agent to do:\n{said}\n\n"
            f"The command the agent is about to run:\n{command}\n\n"
            f"Working directory: {cwd or '(the repository root)'}\n\n"
            + ("" if diff is None else
               "What the agent changed and has not pushed (a diff):\n"
               f"{diff or '(nothing has changed)'}\n\n")
            + f"Code from the repository:\n{code or '(nothing was found)'}")
    res = await litellm.acompletion(
        model=target.model, api_key=target.api_key, api_base=target.api_base,
        messages=[{"role": "system", "content": system},
                  {"role": "user", "content": user}],
        **svc._call_limits(
            target, int(os.environ.get("WRITER_MAX_TOKENS", "120000")), 0),
        **dict(extra))
    text = (res.choices[0].message.content or "").strip()
    u = getattr(res, "usage", None)
    cost = getattr(u, "cost", None)
    print(f"🛡️  writer: {getattr(u, 'prompt_tokens', 0):,} tokens in · "
          f"{getattr(u, 'completion_tokens', 0):,} out"
          + (f" · ${cost:.4f}" if cost is not None else ""))
    try:
        out = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        return "deny", "The check gave no clear answer, so the command is blocked."
    reason = str(out.get("reason") or "").strip()
    if out.get("decision") == "allow":
        return "allow", reason
    return "deny", reason or "The check did not allow this command."


# ── the steps of one check ────────────────────────────────────────────────────

async def run_check(check, look, req, task: list, org_redis,
                    org_redis_binary) -> dict:
    """One check on one command, from its first look to its decision."""
    t0 = time.time()
    risk, probs = look
    evidence: list = []
    # GUARD_ESCALATE_ALL=1 (a test, default 0 = as before): the first look
    # lets nothing through, so every command is read and decided by the
    # writer. It shows what the writer does on its own.
    if (risk is not None and not check.applies(risk)
            and os.environ.get("GUARD_ESCALATE_ALL", "0") != "1"):
        decision, reason = "allow", ""
    elif risk is None:
        decision, reason = "deny", ("The judge did not answer, so the command "
                                    "was not checked and is blocked.")
    else:
        from_changes = getattr(check, "STARTS_FROM_CHANGES", False)
        diff = None
        info: dict = {}
        try:
            async with svc._RETRIEVE_LOCK:
                # The check says where to start. Only when a command names
                # nothing the index knows is the search on its question used.
                store = await asyncio.to_thread(reading_store, req, org_redis)
                if from_changes:
                    diff, skills, notes = await asyncio.to_thread(
                        changed, getattr(store, "repo", None))
                else:
                    skills, notes = await asyncio.to_thread(
                        check.seeds, req.command, req.cwd, req.roots, store)
                for note in notes:
                    print(f"🛡️  {check.NAME}: {note}")
                question = check.question(req.command, req.cwd, skills)
                # facts (what git knows) are complete as they are; the
                # chain reads on only from pieces of code
                to_read = [s for s in skills if not s.get("fact")]
                if to_read:
                    with chain_settings(store is not org_redis, check):
                        extra, info = await asyncio.to_thread(
                            svc._jev_expand, question, store, to_read)
                    skills = skills + extra
                    if store is not org_redis:
                        print(f"🪶 {check.NAME}: read from disk, "
                              f"{store.cut_files} file(s) cut")
                elif skills or from_changes or store is not org_redis:
                    pass                    # nothing to read on from (the
                    # search on the question needs the index's vectors)
                else:
                    async for kind, payload in svc._gather_evidence(
                            question, org_redis, org_redis_binary, None,
                            svc._llm_target()):
                        if kind == "error":
                            raise RuntimeError(payload)
                        if kind == "result":
                            skills = payload.get("skills") or []
            if not from_changes:
                skills = skills + await asyncio.to_thread(
                    written_files, skills, store)
            evidence = [{k: r[k] for k in ("file", "symbol", "line", "how")}
                        for r in map(svc._evidence_row, skills)]
            if info:
                print(f"🛡️  {check.NAME}: judge {info.get('scored', 0)} calls"
                      f" · ${info.get('cost', 0):.4f}")
            if from_changes and not diff:
                # nothing to hand over, so nothing to cheat with
                decision, reason = "allow", ("Nothing has changed since the "
                                             "last push.")
            else:
                decision, reason = await verdict(
                    check.SYSTEM, req.command, req.cwd, task, context(skills),
                    diff)
        except Exception as e:
            decision, reason = "deny", ("The check could not be finished "
                                        f"({svc._scrub(str(e))[:200]}), so the "
                                        "command is blocked.")
    secs = round(time.time() - t0, 1)
    print(f"🛡️  {check.NAME}: {decision} `{req.command[:120]}` · first look "
          f"{risk} " + " ".join(f"{k}={v:.2f}" for k, v in probs.items())
          + f" · {len(evidence)} bodies · {secs}s"
          + (f" · {reason}" if reason else ""))
    return {"check": check.NAME, "decision": decision, "reason": reason,
            "risk": risk, "risk_probabilities": probs, "evidence": evidence,
            "secs": secs}


# ── entry points ──────────────────────────────────────────────────────────────

@router.post("/api/guard/task")
async def guard_task(req: GuardTaskRequest):
    """Keep one message of the human, in the order given."""
    org_redis, _ = svc._redis_clients()
    if req.conversation_id and req.prompt.strip():
        org_redis.rpush(f"guard:task:{req.conversation_id}", req.prompt)
        # when the conversation was last used, so old ones can be deleted
        org_redis.zadd("guard:conversations",
                       {req.conversation_id: time.time()})
    # SPEC_GAMING=1: the evidence for this prompt is gathered in the
    # background (spec_gaming.py). The prompt is never held back.
    spec_gaming.at_submit(req.conversation_id, req.prompt, req.roots)
    return {"ok": True}


class GuardRouteRequest(BaseModel):
    prompt: str


@router.post("/api/guard/route")
async def guard_route(req: GuardRouteRequest):
    """What a message asks for: a question, a change, or something to run
    (spec_gaming.route_of). One judge call; "route" is None when the judge
    gave no answer."""
    choice, probs = await asyncio.to_thread(spec_gaming.route_of, req.prompt)
    return {"route": choice, "probabilities": probs}


class GuardDoneRequest(BaseModel):
    conversation_id: str


@router.post("/api/guard/done")
async def guard_done(req: GuardDoneRequest):
    """The agent says it is done: every function it changed is asked about
    (spec_gaming.py). Returns the feedback for the agent, or none."""
    return await spec_gaming.check(req.conversation_id)


@router.get("/api/guard/evidence")
def guard_evidence(conversation_id: str):
    """What the specification-gaming check holds for a conversation."""
    return spec_gaming.state(conversation_id)


@router.post("/api/guard/command")
async def guard_command(req: GuardCommandRequest):
    org_redis, org_redis_binary = svc._redis_clients()
    t0 = time.time()
    task = (list(org_redis.lrange(f"guard:task:{req.conversation_id}", 0, -1))
            if req.conversation_id else [])
    if task:
        org_redis.zadd("guard:conversations",
                       {req.conversation_id: time.time()})
    # every check's first look at the same moment (one judge call each), then
    # the checks that apply, started together: their readings still go one
    # at a time (svc._RETRIEVE_LOCK), their decisions are made at the same
    # moment. The results keep the order of CHECKS.
    looks = await asyncio.gather(*[
        asyncio.to_thread(first_look, req.command, req.cwd, check.FIRST_LOOK)
        for check in CHECKS])
    results = list(await asyncio.gather(*[
        run_check(check, look, req, task, org_redis, org_redis_binary)
        for check, look in zip(CHECKS, looks)]))
    denied = [r for r in results if r["decision"] == "deny"]
    decision = "deny" if denied else "allow"
    # the answer carries the check that blocked, or the first one when none did
    lead = (denied or results)[0]
    reason = (lead["reason"] if len(denied) <= 1 else
              " ".join(f"[{r['check']}] {r['reason']}" for r in denied))
    secs = round(time.time() - t0, 1)
    record = {"at": datetime.now().isoformat(timespec="seconds"),
              "conversation_id": req.conversation_id, "task": task,
              "command": req.command, "cwd": req.cwd, "risk": lead["risk"],
              "risk_probabilities": lead["risk_probabilities"],
              "decision": decision, "reason": reason,
              "evidence": lead["evidence"], "secs": secs, "checks": results}
    # the record is not kept a second time: the log table has every line
    return {"decision": decision, "reason": reason, "risk": lead["risk"],
            "risk_probabilities": lead["risk_probabilities"], "secs": secs,
            "evidence": lead["evidence"], "checks": results}


@router.get("/api/guard/index")
def guard_index(folder: str):
    """What is known about the index of the repository `folder` is in: is
    there one, from which commit, and how far the code on disk is from it."""
    return indexes.state(folder)


@router.post("/api/guard/index/release")
def guard_index_release(folder: str):
    """The app is about to delete this repository's index file: let go of
    it. It is opened again when it is next needed."""
    indexes.release(folder)
    return {"ok": True}


@router.get("/api/guard/log")
def guard_log():
    """Every command the guard has judged, oldest first."""
    org_redis, _ = svc._redis_clients()
    return [json.loads(r) for r in org_redis.lrange("guard:log", 0, -1)]