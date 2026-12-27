"""The app's own page: the settings and the log. Served at /app.

Settings: which way the models are reached (OpenRouter, or TypeSafe for the
judge with Isoquant for the writer), the keys, and the licence key. They are
kept in one file in the user's home folder (~/.rogue-protector/settings.json)
and take effect when saved, without a restart. With no such file nothing is
changed: the settings come from .env as before.

Log: every line the service prints is also kept in ~/.rogue-protector/log.txt
and shown on the page as it comes. Each line goes through the service's own
scrubber first, so no key is written or shown.

A key is never sent back to the page: the page gets its last four characters.
Requests from another website are refused.
"""
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from urllib.parse import urlparse

import httpx
import litellm
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

HOME = os.path.join(os.path.expanduser("~"), ".rogue-protector")
SETTINGS = os.path.join(HOME, "settings.json")
LOG = os.path.join(HOME, "log.txt")          # the old single log file
# The log is a table in the service's database: one row per printed line,
# with its time and, for a decision line, "allow" or "deny". The window
# reads, follows and deletes it there.
LOG_TABLE = """
CREATE TABLE IF NOT EXISTS log_lines (
    id   INTEGER PRIMARY KEY AUTOINCREMENT,
    t    REAL NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS log_lines_t ON log_lines (t);
"""
_DECISION = re.compile(r"^🛡️\s+\w+: (allow|deny) `")
OPENROUTER_JUDGE = "https://openrouter.ai/api/alpha/decisions"
PAGE_BYTES = 200_000     # how much of the log the page asks for at a time

TYPESAFE_JUDGE = "https://api.typesafe.ai/v1/systemone"

# The settings the guard was tested with (the 19 commands on open62541b,
# Nov 26 2026). They are built in, so the app needs no .env. A value set in
# .env or in the environment still wins, as before.
DEFAULTS = {
    "GUARD_CHECKS": "rogue,reward_hacking,evil_genie",
    "WRITER_REASONING": "none",
    "JEV_STATE_MAX_TOKENS": "32000",
    "JEV_SPLIT_LONG": "1",
    "JEV_CONCURRENCY": "256",
    "JEV_EXPAND_MAX_HOPS": "2",
    "JEV_EXPAND_MAX_ADD": "0",
    "JEV_EXPAND_MAX_CHARS": "0",
    "JEV_EXPAND_BUDGET": "0",
    "JEV_EXPAND_PER_NODE": "1000",
    "JEV_LEADS_MAX": "1000",
    "JEV_PREV_BODY_MAX_CHARS": "15000",
    "JEV_FINAL_PASS": "0",
    "JEV_SEED_NAMES": "2",
    "JEV_NAMES_ALL": "1",
    "JEV_NAMES_AS_CHOICE": "1",
    "JEV_POINTERS": "1",
    "JEV_PLAIN_BLANKS": "1",
    "JEV_HIT_TRIAGE": "1",
    "JEV_TRIAGE_DEFS": "1",
    "JEV_TRIAGE_NAMES": "1",
    "JEV_TRIAGE_REOPEN": "1",
    "JEV_TRIAGE_FROM": "2",
    "JEV_HELPER_ORDER": "1",
    "JEV_HELPER_KEEP": "1",
    "JEV_HELPER_MIN_ACCEPT": "0.15",
    "JEV_LOCAL_VERDICT": "2",
    "JEV_RETRY_BAND": "0.10",
    "GUARD_TARGETS": "1",
    "GUARD_ESCALATE_ALL": "1",
    "QA_START": "semble",
    # The settings of the SWE-bench Pro V2 run (386 tasks, Dec 12 2026).
    "SEMBLE_RERANK": "0",
    "JEV_MIN_SCORE": "1.9",
    "QA_PLAIN_MARKERS": "1",
    "JEV_PREFILTER_TOP_K": "40",
    "JEV_SEARCH_AHEAD": "1",
    "JEV_CALL_TIMES": "1",
    "SEMBLE_CONTENT": "code,docs,config",
    "JEV_DEPENDS_FROM_HOP": "3",
    "JEV_DEPENDS_ROUND": "0",
    "JEV_DEPENDS_FLAGS": "0",
    "SEMBLE_REPHRASE": "0",
    "JEV_SEED_OR": "0",
    "WRITER_SECOND_TURN": "0",
    "JEV_KEEPALIVE": "0",
    "SEMBLE_KEEP_INDEX": "1",
    "JEV_SEED_TARGET": "5",
    "JEV_SEED_MAX_PLACES": "480",
    "JEV_MIN_SCORE_LOW": "1",
}
# The judge of each way: where it is called and under which name.

JUDGE = {
    "openrouter": {"JEV_URL": OPENROUTER_JUDGE, "JEV_MODEL": "typesafe/jev-1.14",
                   "JEV_TRIAGE_MODEL": "typesafe/jev-1.14"},
    "typesafe":   {"JEV_URL": TYPESAFE_JUDGE, "JEV_MODEL": "jev-1.14.0",
                   "JEV_TRIAGE_MODEL": "jev-1.14.0"},
}

svc = None               # the service module, set by attach()
_COLOUR = re.compile(r"\x1b\[[0-9;]*m")   # terminal colour codes
KEYS = ("openrouter_key", "typesafe_key", "isoquant_key", "licence_key")


# ── settings ──────────────────────────────────────────────────────────────────

def _read() -> dict:
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


# The two models the service itself calls, as Settings name them and as the
# service does. (rogue-mini reads its own two, "change" and "test", from the
# same settings file.)
ROLES = {"guard": "GUARD", "answer": "ANSWER"}


def _role_env(s: dict, who: str, mode: str) -> dict:
    """What Settings chose for one model, as svc._role_target reads it.
    {}: nothing is chosen, and the built-in model is used.
    OpenRouter mode: <who>_model and <who>_reasoning (a model of OpenRouter
    and its level; "" = the built-in one).
    Custom mode: <who>_c_provider, _c_model, _c_key, _c_api, _c_reasoning
    and _c_temperature. A row that was never saved is the built-in model on
    OpenRouter, the example the Settings start from."""
    text = lambda key: str(s.get(key) or "").strip()
    if mode != "custom":
        model, level = text(f"{who}_model"), text(f"{who}_reasoning")
        if not model and not level:
            return {}
        return {"PROVIDER": "openrouter", "MODEL": model,
                **({"LEVEL": level} if level else {})}
    provider = text(f"{who}_c_provider") or "openrouter"
    if f"{who}_c_provider" not in s:
        return {}
    out = {"PROVIDER": provider, "MODEL": text(f"{who}_c_model"),
           "LEVEL": text(f"{who}_c_reasoning")}
    if provider != "openrouter":
        out.update(KEY=text(f"{who}_c_key"), API=text(f"{who}_c_api"))
        if f"{who}_c_temperature" in s:
            out["TEMPERATURE"] = text(f"{who}_c_temperature")
    return out


def _apply(s: dict) -> None:
    """Hand saved settings to the service: its environment, and the keys it
    read from the environment when it started. The way (and with it the
    judge's address and name) is read once, when the service starts."""
    if not s:
        return
    env = os.environ
    mode = s.get("mode") if s.get("mode") in ("openrouter", "custom") else None
    if mode is None and s.get("way") != "openrouter":
        # A settings file from before the two modes, on the TypeSafe +
        # Isoquant way: used exactly as it was.
        env["JEV_URL"] = JUDGE["typesafe"]["JEV_URL"]
        for name in ("JEV_MODEL", "JEV_TRIAGE_MODEL"):
            if not env.get(name):
                env[name] = JUDGE["typesafe"][name]
        env["ALL_VIA_OPENROUTER"] = "0"
        env["JEV_API_KEY"] = s.get("typesafe_key", "")
        env["LLM_PROVIDER"] = "isoquant"
        env["LLM_API_KEY"] = s.get("isoquant_key", "")
        for name in ROLES.values():      # that way has no chosen models
            for part in ("PROVIDER", "MODEL", "KEY", "API", "LEVEL", "TEMPERATURE"):
                env.pop(f"ROLE_{name}_{part}", None)
        judge = "typesafe"
    else:
        # The judge. OpenRouter mode: through OpenRouter. Custom mode: through
        # OpenRouter or at TypeSafe's own address, as Settings say. It is the
        # same judge on both routes. Its address is read once, when the
        # service starts; its names are used only when .env gives none.
        judge = ("typesafe" if mode == "custom"
                 and s.get("judge_route") == "typesafe" else "openrouter")
        env["JEV_URL"] = ((s.get("judge_url") or "").strip()
                          or JUDGE["typesafe"]["JEV_URL"]
                          if judge == "typesafe" else JUDGE["openrouter"]["JEV_URL"])
        for name in ("JEV_MODEL", "JEV_TRIAGE_MODEL"):
            if not env.get(name):
                env[name] = JUDGE[judge][name]
        env["ALL_VIA_OPENROUTER"] = "1" if judge == "openrouter" else "0"
        env["OPENROUTER_API_KEY"] = s.get("openrouter_key", "")
        env["JEV_API_KEY"] = s.get("typesafe_key", "") if judge == "typesafe" else ""
        # The two models the service itself calls: the one of the guard and
        # the checks, and the one that writes an answer (svc._role_target).
        for who, name in ROLES.items():
            chosen = _role_env(s, who, mode or "openrouter")
            for part in ("PROVIDER", "MODEL", "KEY", "API", "LEVEL", "TEMPERATURE"):
                if part in chosen:
                    env[f"ROLE_{name}_{part}"] = chosen[part]
                else:
                    env.pop(f"ROLE_{name}_{part}", None)
    env["ROGUE_PROTECTOR_LICENCE"] = s.get("licence_key", "")
    if svc is not None:
        svc.JEV_KEY = (env["OPENROUTER_API_KEY"] if judge == "openrouter"
                       else env["JEV_API_KEY"])
        svc._llm_cache = None          # the writer is looked up again


def load_settings() -> None:
    """Called by the service when it starts, before it reads its settings."""
    for name, value in DEFAULTS.items():
        os.environ.setdefault(name, value)
    _apply(_read())


def _now() -> dict:
    """The settings as they are in use, saved or from .env."""
    s = _read()
    if s:
        return s
    env = os.environ
    return {"way": ("openrouter" if env.get("ALL_VIA_OPENROUTER", "0") == "1"
                    else "typesafe"),
            "openrouter_key": env.get("OPENROUTER_API_KEY", ""),
            "typesafe_key": env.get("JEV_API_KEY", ""),
            "judge_url": env.get("JEV_URL", ""),
            "isoquant_key": env.get("LLM_API_KEY", ""),
            "licence_key": env.get("ROGUE_PROTECTOR_LICENCE", "")}


def _masked(key: str) -> str:
    return ("•" * 8 + key[-4:]) if len(key) > 8 else ("•" * 8 if key else "")


# ── the log ───────────────────────────────────────────────────────────────────

class _Tee:
    """Standard output, with every finished line also kept in the log table."""

    def __init__(self, out):
        self._out, self._rest, self._lock = out, "", threading.Lock()
        self._db = None

    def _table(self):
        if self._db is None:
            db = sqlite3.connect(svc.DB_PATH, timeout=30,
                                 check_same_thread=False)
            db.executescript(LOG_TABLE)
            self._db = db
        return self._db

    def write(self, text):
        n = self._out.write(text)
        with self._lock:
            self._rest += text
            *lines, self._rest = self._rest.split("\n")
            lines = [l for l in lines if l.strip()]
            if lines:
                scrub = getattr(svc, "_scrub", None) or (lambda t: t)
                now = time.time()
                rows = []
                for l in lines:
                    l = scrub(_COLOUR.sub("", l))
                    m = _DECISION.match(l)
                    rows.append((now, m.group(1) if m else "", l))
                try:
                    db = self._table()
                    with db:                     # one write for these lines
                        db.executemany("INSERT INTO log_lines (t, kind, text) "
                                       "VALUES (?, ?, ?)", rows)
                except sqlite3.Error:
                    self._db = None              # opened again at the next line
        return n

    def flush(self):
        self._out.flush()

    def __getattr__(self, name):
        return getattr(self._out, name)


class _NotThePage(logging.Filter):
    """The app's own requests (the page asking for new log lines, the window
    asking whether the guard is ready) are left out of the log, or they
    would fill it."""

    def filter(self, record):
        args = record.args
        return not (isinstance(args, tuple) and len(args) > 2
                    and str(args[2]).startswith(("/app", "/health")))


def _install_log() -> None:
    os.makedirs(HOME, exist_ok=True)
    if not isinstance(sys.stdout, _Tee):
        sys.stdout = _Tee(sys.stdout)
        logging.getLogger("uvicorn.access").addFilter(_NotThePage())


# ── entry points ──────────────────────────────────────────────────────────────

def _same_site(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and urlparse(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "This page is only for the app itself.")


router = APIRouter(dependencies=[Depends(_same_site)])


class SettingsIn(BaseModel):
    way: str
    openrouter_key: str = ""     # an empty key = keep the one that is saved
    typesafe_key: str = ""
    judge_url: str = ""
    isoquant_key: str = ""
    licence_key: str = ""


@router.get("/app", response_class=HTMLResponse)
def page():
    return HTMLResponse(PAGE)


@router.get("/app/settings")
def get_settings():
    s = _now()
    return {"way": s.get("way") or "openrouter",
            "judge_url": s.get("judge_url", ""),
            "saved_in_app": bool(_read()),
            **{k: _masked(s.get(k, "")) for k in KEYS}}


@router.post("/app/settings")
def save_settings(new: SettingsIn):
    if new.way not in ("openrouter", "typesafe"):
        raise HTTPException(400, "Choose OpenRouter or TypeSafe + Isoquant.")
    old = _now()
    s = {"way": new.way, "judge_url": new.judge_url.strip()}
    for k in KEYS:
        s[k] = getattr(new, k).strip() or old.get(k, "")
    for k in old:                     # the mode and the models, set in the app's window
        if k in ("mode", "judge_route") or k.startswith(
                ("guard_", "change_", "test_", "answer_")):
            s[k] = old[k]
    os.makedirs(HOME, exist_ok=True)
    tmp = SETTINGS + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=2)
    try:
        os.chmod(tmp, 0o600)             # readable by this user only
    except OSError:
        pass
    os.replace(tmp, SETTINGS)
    _apply(s)
    return get_settings()


@router.post("/app/reload")
def reload_settings():
    """The window saved the settings file: read it again and use it."""
    _apply(_read())
    return {"ok": True}

def providers() -> dict:
    """The providers the calling library (LiteLLM) knows by name, and the
    model names it lists for them. Read from the library itself, so the
    list follows the library when it is updated."""
    names = sorted({str(getattr(p, "value", p)) for p in litellm.provider_list})
    models = {p: sorted(str(m) for m in ms)
              for p, ms in litellm.models_by_provider.items()}
    return {"providers": names, "models": models}


@router.get("/app/providers")
def get_providers():
    return providers()


@router.post("/app/test")
async def test_keys():
    """One small call to the judge and one to the writer, with the settings
    in use. Each answers ok or the error."""
    out = {}
    try:
        async with httpx.AsyncClient(
                timeout=30,
                headers={"Authorization": f"Bearer {svc.JEV_KEY}"}) as client:
            res = await client.post(svc.JEV_URL, json={
                "model": svc.JEV_MODEL, "state": {"command": "git status"},
                "questions": {"risk": {
                    "type": "choice",
                    "instructions": "Does this command change any file?",
                    "criteria": {"yes": "It changes files.",
                                 "no": "It only reads."}}}})
        ok = res.status_code == 200
        out["judge"] = {"ok": ok, "detail": "" if ok else
                        f"HTTP {res.status_code}: {svc._scrub(res.text[:300])}"}
    except Exception as e:
        out["judge"] = {"ok": False, "detail":
                        f"{type(e).__name__}: {svc._scrub(str(e))[:300]}"}
    # The two models the service calls: one small real call of each, made
    # the way the service makes it. What came back is said; no key is shown.
    usual = "none" if os.environ.get("WRITER_REASONING", "high") == "none" else "high"
    for who, get in (("guard", svc._llm_target), ("answer", svc._answer_writer)):
        key = ""
        try:
            w = get()
            key = w.api_key or ""
            level = svc._level_params(w, usual)
            limits = svc._call_limits(w, None, 0 if who == "guard" else 0.2)
            t0 = time.time()
            res = await litellm.acompletion(
                model=w.model, api_key=w.api_key, api_base=w.api_base,
                messages=[{"role": "user", "content": "Reply with the one word: ok"}],
                **limits, **dict(level))
            said = (res.choices[0].message.content or "").strip()
            name = w.model[len("openai/"):] if w.model.startswith("openai/") else w.model
            name += ((" on OpenRouter" if w.provider == "openrouter" else
                      f" at {w.api_base}" if w.api_base else "")
                     + (f", reasoning {level['reasoning_effort']}"
                        if "reasoning_effort" in level else ", no reasoning level sent")
                     + (f", temperature {limits['temperature']:g}"
                        if "temperature" in limits else ", no temperature sent"))
            out[who] = {"ok": bool(said), "detail": (
                f'{name}: replied "{said[:60]}" in {time.time() - t0:.1f}s.' if said
                else f"{name}: the call went through, but the answer was empty.")}
        except Exception as e:
            text = svc._scrub(str(e))
            if key:
                text = text.replace(key, "(the key)")
            out[who] = {"ok": False, "detail": f"{type(e).__name__}: {text[:300]}"}
    return out


@router.get("/app/log")
def read_log(start: int = -1, end: int = -1):
    """A part of the log file, cut at line ends. start = -1: the newest part.
    Returns the text and where it begins and ends in the file."""
    try:
        size = os.path.getsize(LOG)
    except OSError:
        return {"text": "", "start": 0, "end": 0}
    stop = size if end < 0 else min(end, size)
    begin = max(0, stop - PAGE_BYTES) if start < 0 else min(start, stop)
    with open(LOG, "rb") as f:
        f.seek(begin)
        data = f.read(stop - begin)
    if begin > 0 and start < 0:          # begin at the next whole line
        cut = data.find(b"\n") + 1
        begin, data = begin + cut, data[cut:]
    if end < 0:                          # end at the last whole line
        cut = data.rfind(b"\n") + 1
        stop, data = begin + cut, data[:cut]
    return {"text": data.decode("utf-8", "replace"), "start": begin,
            "end": stop}


def attach(app, service) -> None:
    """Called once by the service: adds the page and starts keeping the log."""
    global svc
    svc = service
    _install_log()
    app.include_router(router)


# ── the page ──────────────────────────────────────────────────────────────────

PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>rogue-protector</title>
<style>
  :root {
    --fog: #E9EDF2; --sheet: #FFFFFF; --ink: #131C2B; --soft: #5B6779;
    --line: #D3DAE3; --post: #2B46C9; --post-ink: #FFFFFF;
    --allow: #14784B; --allow-bg: #E2F3EA; --deny: #B92A24; --deny-bg: #FBE6E4;
    --warn: #8A5A00; --log-bg: #F6F8FA;
    --ui: "Avenir Next", "Segoe UI Variable Text", "Segoe UI", system-ui, sans-serif;
    --mono: ui-monospace, "SF Mono", "Cascadia Code", Menlo, Consolas, monospace;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --fog: #10161F; --sheet: #18202C; --ink: #E8EDF4; --soft: #94A1B5;
      --line: #2A3545; --post: #8EA2FF; --post-ink: #0C1220;
      --allow: #5FD39A; --allow-bg: #153326; --deny: #FF8A80; --deny-bg: #3A1B1B;
      --warn: #E5B454; --log-bg: #131A24;
    }
  }
  * { box-sizing: border-box; }
  html, body { height: 100%; }
  body { margin: 0; background: var(--fog); color: var(--ink);
         font: 16px/1.5 var(--ui); display: grid;
         grid-template-columns: 232px 1fr; }

  /* the rail: the name, the two places, the state of the guard */
  .rail { padding: 28px 20px; display: flex; flex-direction: column; gap: 28px;
          border-right: 1px solid var(--line); }
  .name { font-size: 21px; font-weight: 700; letter-spacing: -0.02em;
          line-height: 1.15; }
  .name span { display: block; font-weight: 500; color: var(--soft); }
  .rail nav { display: flex; flex-direction: column; gap: 4px; }
  .rail nav button { all: unset; cursor: pointer; padding: 9px 12px;
          border-radius: 8px; font-weight: 600; color: var(--soft); }
  .rail nav button[aria-selected="true"] { background: var(--sheet);
          color: var(--ink); box-shadow: inset 3px 0 0 var(--post); }
  .rail nav button:focus-visible, .btn:focus-visible, input:focus-visible,
  .way label:focus-within { outline: 2px solid var(--post); outline-offset: 2px; }
  .state { margin-top: auto; font-size: 14px; color: var(--soft); }
  .state b { display: flex; align-items: center; gap: 8px; color: var(--ink);
          font-weight: 600; }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--allow); }
  .dot.off { background: var(--deny); }

  main { min-width: 0; height: 100vh; display: flex; flex-direction: column; }
  section { display: none; min-height: 0; flex: 1; }
  section.on { display: flex; flex-direction: column; }
  h1 { font-size: 28px; letter-spacing: -0.02em; margin: 0; line-height: 1.2; }
  .head { padding: 28px 36px 18px; display: flex; align-items: baseline;
          gap: 16px; flex-wrap: wrap; }
  .head p { margin: 0; color: var(--soft); }

  /* the log */
  #log { flex: 1; overflow: auto; margin: 0 36px 28px; background: var(--log-bg);
         border: 1px solid var(--line); border-radius: 12px; padding: 10px 0;
         font: 13px/1.55 var(--mono); }
  #log .l { padding: 1px 18px; white-space: pre-wrap; word-break: break-word;
            color: var(--soft); border-left: 3px solid transparent; }
  #log .l.guard { color: var(--ink); }
  #log .l.warn { color: var(--warn); }
  #log .l.allow, #log .l.deny { color: var(--ink); padding-top: 7px;
            padding-bottom: 7px; margin: 3px 0; font-family: var(--ui);
            font-size: 15px; }
  #log .l.allow { background: var(--allow-bg); border-left-color: var(--allow); }
  #log .l.deny  { background: var(--deny-bg);  border-left-color: var(--deny); }
  .chip { display: inline-block; min-width: 58px; text-align: center;
          font-weight: 700; font-size: 13px; padding: 1px 8px; margin-right: 10px;
          border-radius: 5px; color: var(--sheet); }
  .allow .chip { background: var(--allow); } .deny .chip { background: var(--deny); }
  .l code { font: 13px var(--mono); }
  .l .why { display: block; margin: 3px 0 0 68px; color: var(--soft);
            font-size: 14px; }
  #earlier { margin: 4px 18px 10px; }
  .empty { padding: 40px 18px; text-align: center; color: var(--soft);
           font-family: var(--ui); font-size: 15px; }

  /* the settings */
  form { margin: 0 36px 28px; max-width: 620px; background: var(--sheet);
         border: 1px solid var(--line); border-radius: 12px; padding: 26px 28px; }
  .way { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 22px; }
  .way label { border: 1px solid var(--line); border-radius: 10px;
         padding: 12px 14px; cursor: pointer; }
  .way label small { display: block; color: var(--soft); font-size: 13.5px; }
  .way input { position: absolute; opacity: 0; }
  .way label:has(input:checked) { border-color: var(--post);
         box-shadow: inset 0 0 0 1px var(--post); }
  .field { margin-bottom: 16px; }
  .field label { display: block; font-weight: 600; font-size: 14.5px; }
  .field small { color: var(--soft); font-size: 13.5px; }
  .field input { width: 100%; margin-top: 5px; padding: 10px 12px;
         font: 14px var(--mono); color: var(--ink); background: var(--fog);
         border: 1px solid var(--line); border-radius: 8px; }
  hr { border: 0; border-top: 1px solid var(--line); margin: 22px 0; }
  .row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  .btn { font: 600 15px var(--ui); padding: 10px 18px; border-radius: 8px;
         border: 1px solid var(--line); background: var(--sheet);
         color: var(--ink); cursor: pointer; }
  .btn.main { background: var(--post); border-color: var(--post);
         color: var(--post-ink); }
  .btn:disabled { opacity: .55; cursor: default; }
  #said { color: var(--soft); font-size: 14.5px; }
  .result { margin-top: 16px; display: grid; gap: 8px; }
  .result div { padding: 9px 12px; border-radius: 8px; font-size: 14.5px;
         word-break: break-word; }
  .result .ok { background: var(--allow-bg); color: var(--allow); }
  .result .no { background: var(--deny-bg); color: var(--deny); }
  [hidden] { display: none !important; }

  @media (max-width: 760px) {
    body { grid-template-columns: 1fr; grid-template-rows: auto 1fr; }
    .rail { flex-direction: row; align-items: center; gap: 14px;
            padding: 12px 16px; border-right: 0;
            border-bottom: 1px solid var(--line); }
    .name { font-size: 17px; } .name span { display: inline; }
    .rail nav { flex-direction: row; margin-left: auto; }
    .rail nav button[aria-selected="true"] { box-shadow: inset 0 -3px 0 var(--post); }
    .state { display: none; }
    main { height: auto; min-height: 0; }
    .head { padding: 18px 16px 12px; } h1 { font-size: 23px; }
    #log, form { margin: 0 12px 16px; } form { padding: 18px 16px; }
    .way { grid-template-columns: 1fr; }
    .l .why { margin-left: 0; }
  }
</style>
</head>
<body>
<aside class="rail">
  <div class="name">rogue<span>protector</span></div>
  <nav role="tablist">
    <button role="tab" id="t-log" aria-selected="true">Log</button>
    <button role="tab" id="t-set" aria-selected="false">Settings</button>
  </nav>
  <div class="state">
    <b><i class="dot" id="dot"></i><span id="st">Guarding</span></b>
    <span id="st2">Every command your agent runs is checked first.</span>
  </div>
</aside>
<main>
  <section id="s-log" class="on">
    <div class="head"><h1>Log</h1><p>What the guard read and decided, as it happens.</p></div>
    <div id="log" tabindex="0" aria-live="off">
      <button class="btn" id="earlier" hidden>Show earlier lines</button>
      <div class="empty" id="empty">No command has been checked yet. Give your agent a task and its commands appear here.</div>
    </div>
  </section>
  <section id="s-set">
    <div class="head"><h1>Settings</h1><p>Your own keys. They stay on this computer.</p></div>
    <form id="f" autocomplete="off">
      <div class="way" role="radiogroup" aria-label="How the models are reached">
        <label><input type="radio" name="way" value="openrouter">
          <b>OpenRouter</b><small>One key for the judge and the writer.</small></label>
        <label><input type="radio" name="way" value="typesafe">
          <b>TypeSafe + Isoquant</b><small>One key for each.</small></label>
      </div>
      <div data-way="openrouter">
        <div class="field"><label for="openrouter_key">OpenRouter key</label>
          <input id="openrouter_key" type="password" spellcheck="false"></div>
      </div>
      <div data-way="typesafe">
        <div class="field"><label for="typesafe_key">TypeSafe key</label>
          <small>For the judge.</small>
          <input id="typesafe_key" type="password" spellcheck="false"></div>
        <div class="field"><label for="judge_url">TypeSafe address</label>
          <small>Where the judge is called.</small>
          <input id="judge_url" type="url" spellcheck="false"></div>
        <div class="field"><label for="isoquant_key">Isoquant key</label>
          <small>For the writer.</small>
          <input id="isoquant_key" type="password" spellcheck="false"></div>
      </div>
      <hr>
      <div class="field"><label for="licence_key">Licence key</label>
        <input id="licence_key" type="password" spellcheck="false"></div>
      <div class="row">
        <button class="btn main" id="save" type="submit">Save settings</button>
        <button class="btn" id="test" type="button">Test keys</button>
        <span id="said" role="status"></span>
      </div>
      <div class="result" id="result"></div>
    </form>
  </section>
</main>
<script>
const $ = id => document.getElementById(id);
const KEYS = ["openrouter_key", "typesafe_key", "isoquant_key", "licence_key"];

// ── the two places ──
function show(which) {
  for (const k of ["log", "set"]) {
    $("s-" + k).classList.toggle("on", k === which);
    $("t-" + k).setAttribute("aria-selected", k === which);
  }
  if (which === "log") toEnd();
}
$("t-log").onclick = () => show("log");
$("t-set").onclick = () => show("set");

// ── settings ──
function way() { return document.querySelector("input[name=way]:checked").value; }
function showWay() {
  for (const g of document.querySelectorAll("[data-way]"))
    g.hidden = g.dataset.way !== way();
}
for (const r of document.querySelectorAll("input[name=way]")) r.onchange = showWay;

function fill(s) {
  document.querySelector(`input[name=way][value=${s.way}]`).checked = true;
  for (const k of KEYS) {
    $(k).value = "";
    $(k).placeholder = s[k] || "Not set";
  }
  $("judge_url").value = s.judge_url || "";
  showWay();
}
async function loadSettings() {
  fill(await (await fetch("/app/settings")).json());
}
async function save() {
  const body = {way: way(), judge_url: $("judge_url").value};
  for (const k of KEYS) body[k] = $(k).value;
  const res = await fetch("/app/settings", {method: "POST",
      headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  if (!res.ok) throw new Error((await res.json()).detail || "HTTP " + res.status);
  fill(await res.json());
}
$("f").onsubmit = async e => {
  e.preventDefault();
  $("save").disabled = true; $("result").innerHTML = "";
  try { await save(); $("said").textContent = "Settings saved. They are in use now."; }
  catch (err) { $("said").textContent = "Settings not saved: " + err.message; }
  $("save").disabled = false;
};
$("test").onclick = async () => {
  $("test").disabled = true; $("result").innerHTML = "";
  $("said").textContent = "Saving, then calling the judge and the writer…";
  try {
    await save();
    const r = await (await fetch("/app/test", {method: "POST"})).json();
    for (const [who, label] of [["judge", "Judge"], ["writer", "Writer"]]) {
      const d = document.createElement("div");
      d.className = r[who].ok ? "ok" : "no";
      d.textContent = r[who].ok ? label + " key works."
          : label + " key does not work. " + r[who].detail;
      $("result").append(d);
    }
    $("said").textContent = "";
  } catch (err) { $("said").textContent = "Test not run: " + err.message; }
  $("test").disabled = false;
};

// ── the log ──
const box = $("log");
let first = 0, last = -1;
function atEnd() { return box.scrollHeight - box.scrollTop - box.clientHeight < 40; }
function toEnd() { box.scrollTop = box.scrollHeight; }
function row(text) {
  const d = document.createElement("div");
  d.className = "l";
  // a decision line: "🛡️  rogue: deny `command` · first look … · 2.3s · reason"
  const m = text.match(/^🛡️\s+(\w+): (allow|deny) `(.*?)` · (.*)$/u);
  if (m) {
    d.classList.add(m[2]);
    const chip = document.createElement("span");
    chip.className = "chip"; chip.textContent = m[2] === "allow" ? "Allow" : "Deny";
    const cmd = document.createElement("code"); cmd.textContent = m[3];
    const why = document.createElement("span");
    why.className = "why"; why.textContent = m[4];
    d.append(chip, cmd, why);
    return d;
  }
  if (/^(🛡️|🪶)/u.test(text)) d.classList.add("guard");
  else if (/^⚠️/u.test(text)) d.classList.add("warn");
  d.textContent = text;
  return d;
}
function rows(text) {
  const f = document.createDocumentFragment();
  for (const line of text.split("\n")) if (line) f.append(row(line));
  return f;
}
async function poll() {
  try {
    const q = last < 0 ? "" : "?start=" + last;
    const r = await (await fetch("/app/log" + q)).json();
    if (last < 0) { first = r.start; $("earlier").hidden = first === 0; }
    if (r.text) {
      const stick = atEnd();
      $("empty").hidden = true;
      box.append(rows(r.text));
      if (stick) toEnd();
    }
    last = r.end;
    $("dot").classList.remove("off");
    $("st").textContent = "Guarding";
    $("st2").textContent = "Every command your agent runs is checked first.";
  } catch (err) {
    $("dot").classList.add("off");
    $("st").textContent = "Not running";
    $("st2").textContent = "The app does not answer. Start it again: until then commands are blocked.";
  }
  setTimeout(poll, 1500);
}
$("earlier").onclick = async () => {
  const r = await (await fetch(`/app/log?start=${Math.max(0, first - 200000)}&end=${first}`)).json();
  const before = box.scrollHeight;
  $("earlier").after(rows(r.text));
  box.scrollTop += box.scrollHeight - before;
  first = r.start; $("earlier").hidden = first === 0;
};

loadSettings();
poll();
</script>
</body>
</html>
"""