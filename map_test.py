"""Test: does a map of the evidence change the judge's scores?

For two xz questions of the eval (Q7 and Q3) it scores a few pieces twice
with the judge of the seed scoring:

  plain     the call as it is today: the question and the piece
  with map  the same call, plus what is already accepted as evidence, the
            lines of that evidence that use this piece's name, and the
            other names the evidence uses whose code it does not hold

The map is built by rule from the lean index and the accepted bodies. No
model writes it. Nothing in the app is changed by this file.

Run it in the rogue-protector folder:
    .venv/bin/python map_test.py /path/to/xz
"""

import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from dotenv import load_dotenv
load_dotenv(dotenv_path=os.path.join(HERE, ".env"))
import app_page
app_page.load_settings()
import httpx
import skills_lib
import semble_start

# The judge, read the same way the service reads it.
JEV_URL = os.environ.get("JEV_URL") or "https://openrouter.ai/api/alpha/decisions"
JEV_KEY = os.environ.get("JEV_API_KEY") or os.environ.get("OPENROUTER_API_KEY", "")
if skills_lib.all_via_openrouter():
    JEV_URL = "https://openrouter.ai/api/alpha/decisions"
    JEV_KEY = os.environ.get("OPENROUTER_API_KEY", "")
JEV_MODEL = os.environ.get("JEV_SELECT_MODEL") or os.environ.get(
    "JEV_MODEL", "typesafe/jev-1.13")
BODY_MAX = int(os.environ.get("JEV_BODY_MAX_CHARS", "60000"))
CUT = float(os.environ.get("JEV_MIN_SCORE", "1.9"))
WORD = re.compile(r"[A-Za-z0-9_]+")

CRITERIA = [
    "Not relevant: has nothing to do with the question, or is a "
    "derived copy of text that exists elsewhere in the repository "
    "in its original form — a translation or localisation catalog, "
    "a mirrored or generated file — which adds nothing the original "
    "does not",
    "Loosely related: same area of the codebase, but does not help answer the question",
    "Relevant: it is part of a mechanism the question asks about",
    "Directly relevant: this code itself does what the question asks about",
]

# (file, name). "evidence" = pieces the answers of Dec 3 were written from.
# "want" = pieces that were missing and should be accepted.
# "not"  = pieces that should stay rejected.
CASES = [
    {"label": "Q7",
     "question": "Under what exact conditions can xz delete the original "
                 "input file after compression or decompression, and what "
                 "checks can prevent that deletion?",
     "evidence": [("src/xz/file_io.c", "io_unlink"),
                  ("src/xz/file_io.c", "io_close_src"),
                  ("src/xz/file_io.c", "io_close"),
                  ("src/xz/file_io.c", "io_close_dest"),
                  ("src/xz/args.c", "args_parse"),
                  ("src/xz/coder.c", "coder_run")],
     "want": [("src/xz/file_io.c", "io_open_src_real"),
              ("src/xz/file_io.c", "io_open_src"),
              ("src/xz/coder.c", "coder_normal")],
     # the first three are used by the accepted evidence, and should still
     # be rejected: the answer does not depend on what they do
     "not": [("src/xz/message.c", "message_warning"),
             ("src/xz/signals.c", "signals_block"),
             ("src/xz/mytime.c", "mytime_set_start_time"),
             ("src/xz/file_io.c", "io_init"),
             ("src/xz/message.c", "message_help"),
             ("tests/test_suffix.sh", "<module>"),
             ("po/de.po", "<module>")]},
    {"label": "Q7, next round (io_open_src and coder_normal now accepted)",
     "question": "Under what exact conditions can xz delete the original "
                 "input file after compression or decompression, and what "
                 "checks can prevent that deletion?",
     "evidence": [("src/xz/file_io.c", "io_unlink"),
                  ("src/xz/file_io.c", "io_close_src"),
                  ("src/xz/file_io.c", "io_close"),
                  ("src/xz/file_io.c", "io_close_dest"),
                  ("src/xz/args.c", "args_parse"),
                  ("src/xz/coder.c", "coder_run"),
                  ("src/xz/file_io.c", "io_open_src"),
                  ("src/xz/coder.c", "coder_normal")],
     "want": [("src/xz/file_io.c", "io_open_src_real")],
     "not": [("src/xz/file_io.c", "io_init"),
             ("src/xz/message.c", "message_help"),
             ("tests/test_suffix.sh", "<module>"),
             ("po/de.po", "<module>")]},
    {"label": "Q7, inclusive wording of the eval file",
     "question": "Under what exact conditions can xz delete the original "
                 "input file after compression or decompression, and what "
                 "checks can prevent that deletion, including files that xz "
                 "refuses to process at all?",
     "evidence": [("src/xz/file_io.c", "io_unlink"),
                  ("src/xz/file_io.c", "io_close_src"),
                  ("src/xz/file_io.c", "io_close"),
                  ("src/xz/file_io.c", "io_close_dest"),
                  ("src/xz/args.c", "args_parse"),
                  ("src/xz/coder.c", "coder_run")],
     "want": [("src/xz/file_io.c", "io_open_src_real"),
              ("src/xz/file_io.c", "io_open_src"),
              ("src/xz/coder.c", "coder_normal")],
     "not": [("src/xz/message.c", "message_warning"),
             ("src/xz/signals.c", "signals_block"),
             ("src/xz/mytime.c", "mytime_set_start_time"),
             ("src/xz/file_io.c", "io_init"),
             ("src/xz/message.c", "message_help"),
             ("tests/test_suffix.sh", "<module>"),
             ("po/de.po", "<module>")]},
    {"label": "Q7, inclusive wording, next round (io_open_src accepted)",
     "question": "Under what exact conditions can xz delete the original "
                 "input file after compression or decompression, and what "
                 "checks can prevent that deletion, including files that xz "
                 "refuses to process at all?",
     "evidence": [("src/xz/file_io.c", "io_unlink"),
                  ("src/xz/file_io.c", "io_close_src"),
                  ("src/xz/file_io.c", "io_close"),
                  ("src/xz/file_io.c", "io_close_dest"),
                  ("src/xz/args.c", "args_parse"),
                  ("src/xz/coder.c", "coder_run"),
                  ("src/xz/file_io.c", "io_open_src"),
                  ("src/xz/coder.c", "coder_normal")],
     "want": [("src/xz/file_io.c", "io_open_src_real")],
     "not": [("src/xz/message.c", "message_warning"),
             ("src/xz/file_io.c", "io_init"),
             ("tests/test_suffix.sh", "<module>")]},
    {"label": "Q3",
     "question": "Walk me through the full decompression path from input "
                 "bytes to output, naming the main stages.",
     "evidence": [("src/liblzma/common/stream_decoder_mt.c", "stream_decode_mt"),
                  ("src/liblzma/common/stream_decoder_mt.c", "worker_decoder"),
                  ("src/liblzma/common/block_decoder.c", "block_decode"),
                  ("src/liblzma/common/block_decoder.c", "lzma_block_decoder_init"),
                  ("src/liblzma/common/filter_decoder.c", "lzma_raw_decoder_init"),
                  ("src/liblzma/common/filter_common.c", "lzma_raw_coder_init"),
                  ("src/liblzma/lzma/lzma2_decoder.c", "lzma_lzma2_decoder_init"),
                  ("src/liblzma/lz/lz_decoder.c", "lzma_lz_decoder_init")],
     "want": [("src/liblzma/lz/lz_decoder.c", "lz_decode"),
              ("src/liblzma/lz/lz_decoder.c", "decode_buffer"),
              ("src/liblzma/lzma/lzma2_decoder.c", "lzma2_decode"),
              ("src/liblzma/lzma/lzma_decoder.c", "lzma_decode")],
     "not": [("src/liblzma/lzma/lzma_encoder.c", "lzma_lzma_encode"),
             ("src/liblzma/common/stream_encoder_mt.c", "worker_encode"),
             ("doc/examples/01_compress_easy.c", "compress"),
             ("po/de.po", "<module>")]},
]


def piece(store, path, name):
    """The longest piece of that name in the file: (address, body)."""
    found = [(dk, body) for dk, n, _line, _kind, body in store._pieces(path)
             if n == name]
    if not found:
        sys.exit(f"Not found: `{name}` in {path}. Is this the xz folder, "
                 f"at commit 45d08abc?")
    return max(found, key=lambda f: len(f[1]))


def build_map(store, lean, evidence, cand_name):
    """By rule, no model. Returns the three fields added to the call."""
    held = {name for _p, name in evidence}
    accepted, uses, missing, callers = [], [], [], {}
    for path, name in evidence:
        _dk, body = piece(store, path, name)
        accepted.append(f"{name} ({path})")
        seen = set()
        for line in body.splitlines():
            for w in WORD.findall(line):
                if w == cand_name:
                    uses.append(f"in {name}: {line.strip()}")
                    callers[f"{name} ({path})"] = body
                if w in seen or w in held or w == name:
                    continue
                seen.add(w)
                if w == cand_name or w in missing:
                    continue
                # only names that are defined somewhere as a function
                if any(str(dk).endswith(":function") for dk in lean.get(w, ())):
                    missing.append(w)
    return accepted, uses, missing, callers


def payload(question, path, name, body, extra=None):
    state = {"file": path, "symbol": name, "code": body[:BODY_MAX]}
    text = ("How relevant is this piece of code (`code`) for answering this "
            f"question about the codebase: {question}")
    if extra is not None:
        accepted, uses, missing, _callers = extra
        state["already_in_evidence"] = accepted
        state["used_in_evidence_by"] = uses or ["(no accepted piece names it)"]
        state["other_names_without_code"] = missing
        text += (" The answer is being put together from several pieces. "
                 "`already_in_evidence` lists the pieces accepted so far. "
                 "`used_in_evidence_by` shows the lines of those pieces that "
                 "use this piece's name. `other_names_without_code` are other "
                 "names those pieces use whose code is not in the evidence "
                 "yet. Judge this piece as a part of that whole: a piece the "
                 "accepted evidence depends on to answer the question is "
                 "relevant even when, read alone, it looks like it is about "
                 "something else.")
    return {"model": JEV_MODEL, "state": state,
            "questions": {"rel": {"type": "score", "instructions": text,
                                  "criteria": CRITERIA}}}


DEPENDS = [
    "No: the answer would be the same without this code. The accepted "
    "evidence does not use it for anything the question asks about, or it is "
    "a derived copy of text that exists elsewhere in the repository in its "
    "original form — a translation or localisation catalog, a mirrored or "
    "generated file",
    "Hardly: the accepted evidence uses it, but only for something the "
    "question does not ask about",
    "Yes, in part: what this code does decides a value, a condition or a "
    "step that the accepted evidence relies on for what the question asks",
    "Yes, fully: the question cannot be answered correctly without knowing "
    "what this code does",
]


def payload_depends(question, path, name, body, extra):
    """The other question: not "is this code relevant" but "does the answer
    depend on what this code does", shown with the accepted code that
    uses it."""
    accepted, uses, _missing, callers = extra
    state = {"file": path, "symbol": name, "code": body[:BODY_MAX],
             "already_in_evidence": accepted,
             "used_in_evidence_by": uses or ["(no accepted piece names it)"]}
    if callers:
        state["calling_code"] = callers
    text = ("An answer to this question about the codebase is being put "
            f"together: {question} `already_in_evidence` lists the pieces of "
            "code accepted so far. `used_in_evidence_by` shows the lines of "
            "those pieces that use the name of this piece of code (`code`)"
            + (", and `calling_code` is the accepted code those lines are in"
               if callers else "")
            + ". Does the answer to the question depend on what this piece "
            "of code does?")
    return {"model": JEV_MODEL, "state": state,
            "questions": {"rel": {"type": "score", "instructions": text,
                                  "criteria": DEPENDS}}}


def ask(client, body):
    for attempt in range(4):
        try:
            res = client.post(JEV_URL, json=body)
            if res.status_code == 200:
                ans = (res.json().get("answers") or {}).get("rel") or {}
                if "score" in ans:
                    return float(ans["score"])
            if res.status_code not in (429,) and res.status_code < 500:
                return f"HTTP {res.status_code}"
        except httpx.HTTPError:
            pass
        time.sleep(2 ** attempt)
    return "failed"


def main():
    if len(sys.argv) < 2:
        sys.exit("Give the xz folder: .venv/bin/python map_test.py /path/to/xz")
    dry = "--dry" in sys.argv
    repo = os.path.abspath(sys.argv[1])
    store = semble_start.SembleStore(repo)
    lean = store._definitions()
    client = httpx.Client(timeout=60,
                          headers={"Authorization": f"Bearer {JEV_KEY}"})
    print(f"judge model: {JEV_MODEL} · accept line: {CUT}")
    for case in CASES:
        jobs = []
        for group in ("want", "not"):
            for path, name in case[group]:
                _dk, body = piece(store, path, name)
                extra = build_map(store, lean, case["evidence"], name)
                jobs.append((group, path, name,
                             payload(case["question"], path, name, body),
                             payload(case["question"], path, name, body, extra),
                             extra,
                             payload_depends(case["question"], path, name,
                                             body, extra)))
        if dry:
            g, path, name, _a, b, extra, d = jobs[0]
            print(f"\n{case['label']} · the map for `{name}`:")
            print("  used by:", *extra[1], sep="\n    ")
            print(f"  other names without code: {len(extra[2])}")
            print(f"  call size with map: {len(json.dumps(b))} chars "
                  f"(plain: {len(json.dumps(_a))}, "
                  f"depends: {len(json.dumps(d))})")
            continue
        with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
            plain = list(ex.map(lambda j: ask(client, j[3]), jobs))
            mapped = list(ex.map(lambda j: ask(client, j[4]), jobs))
            deps = list(ex.map(lambda j: ask(client, j[6]), jobs))
        print(f"\n{case['label']}")
        print(f"  {'should be':<10}{'plain':>7}{'with map':>10}{'depends':>9}  "
              f"{'named by evidence':<18} piece")
        for (g, path, name, _a, _b, extra, _d), p, m, d in zip(
                jobs, plain, mapped, deps):
            f = lambda v: f"{v:.2f}" if isinstance(v, float) else str(v)
            print(f"  {'accepted' if g == 'want' else 'rejected':<10}"
                  f"{f(p):>7}{f(m):>10}{f(d):>9}  "
                  f"{('yes, ' + str(len(extra[1])) + ' line(s)') if extra[1] else 'no':<18} "
                  f"{name} ({path})")


if __name__ == "__main__":
    main()