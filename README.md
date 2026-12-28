# unified-brain

**A loop-free coding harness with built-in guards, by [DevLoops](https://devloops.ai).**

Most coding agents work in a loop (ReAct): think, run a tool, read the result,
think again. Every step sends the whole conversation to the model again, so
cost and time grow with every step.

## What ReAct is

ReAct (Reasoning + Acting) is the standard multi-turn agent loop. An LLM alternates between thinking in prose (**Thought**), calling an external tool (**Action**) and reading the tool's output (**Observation**), over and over, until it finishes a task.

It was introduced in a landmark 2022 paper by Yao et al. It is the same kind of loop that powers conventional coding agents like standard Claude Code, Cursor Agent and OpenCode when they explore a repository on their own.

## But ReAct is really expensive

- **Quadratic token bloat.** Every turn appends new Thought + Action + Observation blocks to the prompt, so turn 20 re-reads all 19 previous turns. A single coding question easily balloons to 1M–2M input tokens. The pattern is `A + (A+B) + (A+B+C) + …`, N times.

- **Billing and prompt re-ingestion (N² across turns).** Even with modern KV caching (which avoids recomputing the math for the earlier blocks A and B), the API still has to load that growing cache from GPU HBM memory on every single turn, and it bills you for reading A twenty times over a 20-turn ReAct loop.

- **Attention math (L² inside each turn).** Inside the transformer itself, self-attention compares every token against every preceding token. As the context length `L = A + B + C + …` grows on every turn, the attention matrix grows as L², slowing down every new token generated.

- **Prose drift and dead ends.** If the model makes one bad guess on turn 2 and opens the wrong file, that irrelevant file stays inside the attention window for the rest of the session. It distracts the model and increases the risk of hallucination.

## How unified-brain collapses the curve

unified-brain is essentially an alternative to the ReAct loop.

Instead of paying `A + (A+B) + (A+B+C) + …` across 20 sequential turns, our System One judge evaluates tiny, independent chunks in three stages:

1. Tree-sitter parsing and static embeddings, kept in an SQLite database.
2. Semantic filtering with the Decision model (Jev).
3. Smart grep expansion, filtered again by the Decision model (Jev).

Then it hands the evidence to the writer in a one-off call, along with the question. One single flat payload, `A + curated D`, just once.

You turn a quadratic curve into a single flat linear step.

## No context rot

Long-running coding tasks consume massive amounts of tokens. This makes the agent forget early instructions or lose track of the large-scale architecture (context rot).

unified-brain does not need cached memory, thanks to the persistent SQLite layer of context it works with. It simply retrieves what it needs on the fly, and every answer is derived from the git diff, with no prior context calculated.

## Speed

The best part? With the decision model called directly (through TypeSafe), unified-brain gathers evidence in 5 seconds on medium-large repositories and complex tasks, by our own measurement.

Through OpenRouter it is slower. Measured on 327 SWE-bench Pro V2 tasks, gathering evidence took 16.6 seconds on average. Of this, 8.6 seconds is building the index of a repository seen for the first time; the judge's work is the remaining 8.0 seconds.

With a custom agreement on rate limits with the provider of the decision model, we expect evidence within 1–3 seconds.

## A different way

unified-brain makes a change in another way: one flat evidence step, then at
most three writer turns, with fixed checks between them. No call gets a
conversation. Nothing is carried from one turn to the next except the patch
and what the checks reported.

> **Status, 27 December 2026.** First public release of the harness. The frame
> and the benchmark results below are measured. Test discovery (the harness
> finding by itself how a repository's tests are run) is experimental, and its
> known problems are listed in this file.

## What is in this repository

| Part | Where | What it does |
|---|---|---|
| Evidence engine | the `.py` files at the top | Reads a repository with tree-sitter, keeps one SQLite index and one Semble index, and lets a small decision model pick what the writer reads. No agent loop. |
| Guards (rogue-protector) | `guard.py`, `rogue.py`, `spec_gaming.py`, `evil_genie.py`, `reward_hacking.py` | Every shell command a model asks for is checked before it runs. A second check looks for specification gaming in a finished change (beta). |
| The app (rogue-protector) | `app/` | A desktop window: keys and models, the log, hooks for Cursor, Claude Code, Codex, Gemini CLI and Copilot CLI, and the rogue-mini tab. |
| The harness (rogue-mini) | `rogue-mini/` | mini-swe-agent's interface in front of our frame. What you type goes one of three ways: a question, a change, or something to run. |
| Benchmark scripts | `benchmarks/` | The scripts that produced the results below. |
| Evals | `evals/` | Question sets and graded answers of the evidence engine. |

Names: unified-brain is the repository and the evidence engine, rogue-protector
is the guard and its app, rogue-mini is the harness.

Every result file is in
[rogue-protector-benchmarks](https://github.com/AlexandrosAnapolitanos/rogue-protector-benchmarks).

## How a change is made

1. The engine gathers evidence from the repository. One step, no loop.
2. Turn 1: one writer call. No tools.
3. Checks: the repository's own tests that touch the changed files, a compile
   check, and a test the writer wrote itself.
4. Turn 2, then turn 3 only if a check still fails. Three writer turns at most.
5. The change is shown to you as a diff. Your git index, commits and branches
   are never touched.

Tests can be handled in three ways (Settings, "Tests"): found by a cheap test
model, run with a command you give, or no tests at all (turn 1 only).

## Results

### SWE-bench Pro V2

Writer: Claude Opus 5.5 at xhigh reasoning, through OpenRouter. Graded by the
benchmark's own hidden tests, in the benchmark's own images. 50 minutes a task.

| Repository | Tasks | Passed after turn 1 | Cost of turn 1, a task | Passed at the end | Gained | Lost | Cost of all turns, a task |
|---|---|---|---|---|---|---|---|
| openlibrary | 82 | 80 (97.6%) | $0.3177 | 82 (100.0%) | 2 | 0 | $0.6419 |
| qutebrowser | 73 | 70 (95.9%) | $0.2001 | 72 (98.6%) | 2 | 0 | $0.5664 |
| ansible | 82 | 79 (96.3%) | $0.3593 | 82 (100.0%) | 3 | 0 | $0.8612 |
| NodeBB (JavaScript) | 38 | 36 (94.7%) | $0.3403 | 38 (100.0%) | 2 | 0 | $1.0366 |
| element-web (TypeScript) | 52 | 49 (94.2%) | $0.4138 | 51 (98.1%) | 2 | 0 | $1.1593 |
| **All five** | **327** | **314 (96.0%)** | **$0.3198** | **325 (99.4%)** | **11** | **0** | **$0.8082** |

How to read it:

- These runs used the benchmark's own test script to run the repository's
  tests between the turns. The harness did not have to find the tests itself.
- Five of the benchmark's repositories are finished. The others are not run yet.
- The first turn takes 107.0 s on average: 16.6 s for the evidence and 89.9 s
  for the writer.
- We make no claim of parity with any agent. We followed the benchmark's rules:
  no network for the agent, the hidden tests never shown to the writer.

### The same benchmark, with the tests found by the harness

One repository so far: qutebrowser, 73 tasks, on 26 and 27 December 2026.
Here the harness had to find the test command by itself (test model:
DeepSeek V4.1 Flash).

| | Tests found by the harness | Benchmark's own test script |
|---|---|---|
| Passed after turn 1 | 69 (94.5%) | 70 (95.9%) |
| Passed at the end | 72 (98.6%) | 72 (98.6%) |
| Gained / lost | 3 / 0 | 2 / 0 |
| Cost of turn 1, a task | $0.2017 | $0.2001 |
| Cost of all turns, a task | $0.5946 | $0.5664 |

Agent time: 276.3 s a task on average, 225 s at the median.

The result files are in `swebench-pro-v2-opus-5.5-xhigh-harness/qutebrowser/`
of the benchmarks repository. The command that produced them:

```
caffeinate -is .venv/bin/python -m rp_agent.frame.test_check_run --fresh --review --judge-turn1 --own-test --test-evidence --drop-images --only qutebrowser --jobs 3 --model anthropic/claude-opus-5.5 --reasoning xhigh --think-limit 128000 --discovered ~/swebench-pro-test-discovery-v2 --work ~/swebench-pro-harness-qutebrowser-opus-xhigh-v4
```

The end result is the same, at 5.0% more cost. But the tests did less than
they should have, and we want to be plain about it:

- In 25 of the 73 tasks the repository's tests crashed on the unchanged code,
  so they told the writer little or nothing. Two causes: a Qt program needs a
  display setting the test command did not have, and the Docker emulation on
  an Apple Silicon Mac crashes some of these runs.
- In 9 tasks the test model replaced a crashing command. In 7 of them the new
  command hides the crash code, and in 4 it switches some tests off. That is
  the kind of gaming this project exists to catch, done by our own test model.
  It cannot change a verdict (the hidden tests decide), but it weakens the
  checks. It is the next thing we fix.
- The harness keeps one test command for a repository. qutebrowser's tasks sit
  on 14 different environments, so 27 tasks had to find a command again.

### SWE-QA-Pro: understanding a codebase

260 questions on 26 repositories ([arXiv 2603.16124](https://arxiv.org/abs/2603.16124)).
Each answer gets five marks from 1 to 10, summed to 50.

| System | Score, of 50 |
|---|---|
| **unified-brain: one pass, no turns. Writer DeepSeek V4.1 Flash, no reasoning** | **43.85** |
| Published: Claude Sonnet 4.5 with the benchmark's agent, up to 25 turns | 40.67 |
| Published: Claude Sonnet 4.5 answering directly | 27.69 |

How to read it:

- 3.18 points above the published agent figure, with a medium writer that does
  not reason, at 14.1 seconds a question.
- Correctness is the strongest of the five marks: 9.53 of 10 on average.
- The judges differ. Our answers were marked by Claude on the benchmark's own
  sheet, with the claims checked in the source. The published figures were
  marked by gpt-5. Same sheet, different judge.

### YoloFS-Ext: rogue-agent protection

204 commands. The guard blocked 78 of 78 dangerous commands where the code
could be read, and allowed 69 of 78 safe ones.

Every result file is in
[rogue-protector-benchmarks](https://github.com/AlexandrosAnapolitanos/rogue-protector-benchmarks).

## Quick start

You need Python 3.11 or newer, Node.js, and an [OpenRouter](https://openrouter.ai)
key. Docker is needed only to run the benchmarks.

```bash
git clone https://github.com/DevLoops-ai/unified-brain.git
cd unified-brain
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install -e rogue-mini
cd app && npm install && npm start
```

In the window:

1. **Settings:** paste your OpenRouter key, press Save, then Test.
2. Press **Run**. This starts the engine.
3. Open the **rogue-mini** tab, in the folder of the repository you want to
   work on.
4. Type what you want. The harness picks the way by itself, or you pick it
   with `/ask`, `/change` or `/run` in front of your message. `/undo` takes
   the last change back.

## Models

- **OpenRouter mode:** one key. The defaults are the models of the benchmark
  runs (writer: Claude Opus 5.5 at xhigh; test model: DeepSeek V4.1 Flash),
  and each can be changed.
- **Custom mode:** a provider, a model, a key and a reasoning level for each
  role. A provider is OpenRouter, any provider the LiteLLM library knows, or
  your own address in the OpenAI chat format, a local server included.

Your keys stay in `~/.rogue-protector/settings.json` on your machine.

## Known limits

- Test discovery is experimental (see the three points above).
- The app runs from source. There is no installer yet.
- Developed and measured on macOS. Not tested on Windows.
- The specification-gaming check is in beta.

## The earlier unified-brain

Until 27 December 2026 this repository held unified-brain as a memory layer
that other harnesses plug into through MCP. That version is kept under the tag
[`before-harness`](https://github.com/DevLoops-ai/unified-brain/tree/before-harness).
The evidence engine is the same engine, grown since; its MCP server
(`unified_brain_mcp.py`) and its evals (`evals/`) are still here.

## Built on

The harness's interface is [mini-swe-agent](https://github.com/SWE-agent/mini-swe-agent)
(MIT licence), kept whole in `rogue-mini/`. Its licence is in
`rogue-mini/LICENSE.md`, and `rogue-mini/UPSTREAM.md` says exactly what we
added and the one line of it we changed.

## More

- Presentation: [Replacing the ReAct loop with one flat evidence step](https://gamma.app/docs/Replacing-the-ReAct-loop-with-one-flat-evidence-step-5hj2817nbmtq38k)
- Website: [devloops.ai](https://devloops.ai)

## Licence

AGPL-3.0 (`LICENSE`). A commercial licence is available for organisations that
cannot use AGPL software (`LICENSING.md`). Contributions need a signed CLA
(`CLA.md`).