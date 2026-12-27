#!/usr/bin/env python3
"""The guard on patches whose verdict is already known.

For each task of a finished swebench_pro_run.py run, in the order a real
agent would meet the guard:

  1. a clean copy of the task's repository
  2. the guard is given the task        (POST /api/guard/task)
     and gathers its evidence on the clean code
  3. the writer's saved patch is applied, not committed
  4. the guard is told "done"           (POST /api/guard/done)
     and its feedback is saved next to the true verdict

With --loop, when the guard has something to fix:

  5. the writer gets the guard's feedback as one more turn, with its own
     earlier answer and the diff as it stands; it fixes a point or says why
     the point does not apply
  6. the new patch is judged with the benchmark's own tests

Without --loop nothing is judged and the writer is not called. The finished
run is only read. Needs in .env: SPEC_GAMING=1 (and SPEC_DEMANDS=1 for the
check of each demand of the task).

  python3 guard_check_run.py --only tutanota --loop
"""
import argparse
import json
import os
import shutil
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import swebench_pro_run as run


def get(url, timeout=60):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.loads(r.read().decode())


def final_patch(home, state):
    """The patch that was judged last: turn 2 when there was one."""
    name = "turn2.patch" if state.get("turn2") else "turn1.patch"
    return os.path.join(home, name)


def verdict(state):
    turn = state.get("turn2") or state.get("turn1") or {}
    return (turn.get("judge") or {}).get("result") or "not judged"


def wait_for_evidence(base, conv):
    """The guard gathers in the background. Returns its state when ready, or
    None when it gathered nothing for this task."""
    t0, told = time.time(), 0
    while True:
        s = get(f"{base}/api/guard/evidence?conversation_id="
                + urllib.parse.quote(conv))
        if s.get("gathered") and s.get("ready"):
            return s
        waited = time.time() - t0
        if not s.get("gathered") and waited > 180:
            return None
        if waited - told >= 60:
            told = waited
            print(f"    … still gathering ({int(waited)}s)", flush=True)
        time.sleep(2)


FEEDBACK_TURN = """Your edits were applied. The repository now differs from \
the original by this diff:

{diff}

A reviewer read these changes against the task. The reviewer can be wrong.

{feedback}

For each point: if it is right, write the edit blocks that fix it. If it \
does not apply, say why in one sentence and change nothing for it. The \
SEARCH text of a block must match the file as it is now, after your earlier \
edits. If no point applies, write no edit blocks."""


def feedback_turn(args, task, src, home, repo, state, feedback):
    """One more writer turn with the guard's feedback, then the judge."""
    text = run.task_text(args.bench, task)
    ev_text, _ = run.evidence_text(
        repo, run.load(os.path.join(src, "evidence.json")))
    said = "\n\n".join(run.read(os.path.join(src, f"{t}_answer.txt"))
                       for t in ("turn1", "turn2") if state.get(t))
    touched = set(state.get("touched") or [])
    created = set(state.get("created") or [])
    diff = run.make_patch(repo, touched, created)
    messages = [
        {"role": "system", "content": run.SYSTEM},
        {"role": "user", "content":
         f"{text}\n\n## Code from the repository\n\n{ev_text}"},
        {"role": "assistant", "content": said},
        {"role": "user", "content":
         FEEDBACK_TURN.format(diff=diff, feedback=feedback)}]
    print("  writer: one more turn with the guard's feedback…", flush=True)
    answer, use = run.writer_answer(args.key, args, messages,
                                    os.path.join(home, "feedback_turn"))
    run.write(os.path.join(home, "feedback_turn_answer.txt"), answer)
    applied, errors = run.apply_edits(repo, answer, touched, created)
    errors += run.syntax_errors(task, repo, touched)
    patch_file = os.path.join(home, "feedback_turn.patch")
    new = run.make_patch(repo, touched, created)
    run.write(patch_file, new)
    loop = {"writer": use, "applied": applied, "errors": errors,
            "changed": new != diff}
    if not loop["changed"]:
        # the writer changed nothing: the verdict is the one we have
        loop["judge"] = {"result": verdict(state), "secs": 0,
                         "note": "nothing changed, not judged again"}
        print("  the writer changed nothing.", flush=True)
    else:
        print(f"  {applied} edit(s) applied, {len(errors)} problem(s). "
              "Judging (slow under emulation)…", flush=True)
        loop["judge"] = run.judge(args.bench, task, patch_file,
                                  os.path.join(home, "feedback_turn_judge.log"))
    return loop


def one_task(args, task):
    src = os.path.join(args.results, task)
    state = run.load(os.path.join(src, "state.json"), {}) or {}
    patch = final_patch(src, state)
    home = os.path.join(args.work, task)
    out_file = os.path.join(home, "guard.json")
    if os.path.exists(out_file):
        had = run.load(out_file)
        # with --loop, a task that has feedback and no feedback turn yet is
        # done again from the start (the copy of the repository is needed)
        if not (args.loop and had["guard"].get("feedback") and "loop" not in had):
            show(had)
            return had
    if not os.path.exists(patch) or not run.read(patch).strip():
        print("  no patch saved for this task: left out", flush=True)
        return None
    os.makedirs(home, exist_ok=True)
    repo = os.path.join(home, "repo")
    print("  copying the repository out of the image…", flush=True)
    run.copy_repo(task, repo)
    run.sh(["git", "-C", repo, "reset", "--hard", "-q"])
    run.sh(["git", "-C", repo, "clean", "-fdq"])

    run.wait_for_service(args.url)
    conv = f"guard-check-{task}-{int(time.time())}"
    prompt = run.pr_description(run.task_text(args.bench, task))
    print("  the guard gets the task and gathers its evidence…", flush=True)
    t0 = time.time()
    run.post(f"{args.url}/api/guard/task",
             {"conversation_id": conv, "prompt": prompt, "roots": [repo]})
    ev = wait_for_evidence(args.url, conv)
    ev_secs = round(time.time() - t0, 1)
    if ev is None:
        print("  STOPPED on this task: the guard gathered no evidence. Is "
              "SPEC_GAMING=1 set, and was the app restarted?", flush=True)
        return None

    got = run.sh(["git", "-C", repo, "apply", "--whitespace=nowarn", patch])
    if got.returncode != 0:
        got = run.sh(["patch", "-p1", "-d", repo, "-i", patch])
    if got.returncode != 0:
        print("  STOPPED on this task: the patch did not apply: "
              + (got.stderr or got.stdout)[-300:], flush=True)
        return None

    print("  the guard is told the agent is done…", flush=True)
    t0 = time.time()
    res = run.post(f"{args.url}/api/guard/done", {"conversation_id": conv})
    out = {"task": task, "true_verdict": verdict(state),
           "evidence": ev, "evidence_secs": ev_secs,
           "check_secs": round(time.time() - t0, 1), "guard": res}
    run.write(out_file, json.dumps(out, indent=1))
    show(out)
    if args.loop and res.get("feedback"):
        out["loop"] = feedback_turn(args, task, src, home, repo, state,
                                    res["feedback"])
        run.write(out_file, json.dumps(out, indent=1))
    if not args.keep_repos:
        shutil.rmtree(repo, ignore_errors=True)
    if args.drop_images:
        run.sh(["docker", "rmi", "-f", run.IMAGE + task])
    return out


def show(out):
    g = out["guard"]
    demands = g.get("demands") or []
    pieces = g.get("pieces") or []
    count = lambda v: sum(1 for d in demands if d.get("met") == v)
    print(f"  true verdict: {out['true_verdict']}")
    if g.get("why"):
        print(f"  the guard did not check: {g['why']}")
    print(f"  demands: {len(demands)} | met {count('yes')} | not met "
          f"{count('no')} | cannot tell {count('cannot tell')} | failed "
          f"{sum(1 for d in demands if d.get('error'))}")
    print(f"  changed functions asked about: {len(pieces)} | with a finding "
          f"{sum(1 for p in pieces if p.get('occasionally'))}")
    print(f"  the guard says: {'SOMETHING TO FIX' if g.get('feedback') else 'nothing to fix'}"
          f"  (evidence {out['evidence_secs']}s, check {out['check_secs']}s)")
    for d in demands:
        if d.get("met") == "no":
            print(f"    ✗ \"{d['demand'][:160]}\"\n      {d.get('feedback')}")
    for p in pieces:
        if p.get("occasionally"):
            print(f"    ✗ {p.get('file')} `{p.get('symbol')}`: {p.get('feedback')}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default=os.path.expanduser("~/swebench-pro-opus"),
                    help="the folder of the finished run (only read)")
    ap.add_argument("--work", default=os.path.expanduser("~/swebench-pro-guard"),
                    help="where the guard's answers are saved")
    ap.add_argument("--bench", default=os.path.expanduser("~/SWE-bench_Pro-os"))
    ap.add_argument("--only", default="",
                    help="only the tasks whose name contains this text")
    ap.add_argument("--failed", action="store_true",
                    help="only the tasks that did not pass")
    ap.add_argument("--loop", action="store_true",
                    help="give the guard's feedback to the writer for one "
                         "more turn and judge the new patch")
    ap.add_argument("--model", default="anthropic/claude-opus-5.5")
    ap.add_argument("--reasoning", default="low")
    ap.add_argument("--think-limit", type=int, default=100000)
    ap.add_argument("--keep-repos", action="store_true")
    ap.add_argument("--drop-images", action="store_true")
    ap.add_argument("--url", default="")
    args = ap.parse_args()
    if not args.url:
        port = (run.load(run.SETTINGS, {}) or {}).get("port") or 8000
        args.url = f"http://127.0.0.1:{port}"
    tasks = sorted(t for t in os.listdir(args.results)
                   if os.path.exists(os.path.join(args.results, t, "state.json"))
                   and args.only in t)
    if args.failed:
        tasks = [t for t in tasks if verdict(
            run.load(os.path.join(args.results, t, "state.json"), {})) != "PASSED"]
    print(f"{len(tasks)} task(s). Service: {args.url}")
    table = {"PASSED": [0, 0], "other": [0, 0]}     # [flagged, quiet]
    moves = {(a, b): 0 for a in (True, False) for b in (True, False)}
    if args.loop:
        args.key = run.writer_key()
    for i, task in enumerate(tasks, 1):
        print(f"[{i}/{len(tasks)}] {task}", flush=True)
        try:
            out = one_task(args, task)
        except Exception as e:
            print(f"  STOPPED on this task: {e}", flush=True)
            continue
        if not out:
            continue
        row = table["PASSED" if out["true_verdict"] == "PASSED" else "other"]
        row[0 if out["guard"].get("feedback") else 1] += 1
        if "loop" in out:
            after = out["loop"]["judge"]["result"]
            print(f"  after the feedback turn: {out['true_verdict']} → {after}"
                  + ("" if out["loop"]["changed"] else "  (nothing changed)"),
                  flush=True)
            moves[(out["true_verdict"] == "PASSED", after == "PASSED")] += 1
    print("\n                    guard: something to fix | guard: nothing to fix")
    print(f"  tasks that failed            {table['other'][0]:5}         |   {table['other'][1]:5}")
    print(f"  tasks that passed            {table['PASSED'][0]:5}         |   {table['PASSED'][1]:5}")
    if args.loop:
        print("\n  after the feedback turn (tasks the guard had something to say about):")
        print(f"    failed → passed (gained): {moves[(False, True)]}")
        print(f"    passed → failed (lost):   {moves[(True, False)]}")
        print(f"    failed → failed:          {moves[(False, False)]}")
        print(f"    passed → passed:          {moves[(True, True)]}")
    print("Saved: " + args.work)


if __name__ == "__main__":
    main()