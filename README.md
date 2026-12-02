# adaptive-context

Adaptive context management for LLM-based Python debugging: **adaptive retrieval, compression, sequencing, and token-budget management**,
plus a benchmark that scales to thousands of generated bug cases and repos with thousands of chunks.
Zero required dependencies (pure standard library). Python 3.10+.

Milestone 2 adds an optional LangGraph agent with native tools, real-repository
fix checking, and dataset/evidence tooling. The final phase adds a small-planner / large-solver agent and a web UI
that replays saved runs. Start with
[Deep's implementation and experiment handoff](docs/report/deep_handoff.md)
for datasets, saved results and the deferred stakeholder-reference run.

**Final submission:** branch `main`, tag `final-submission` (the commit graded for the final project).
Sections below: [setup](#setup-and-configuration), [reproduce the results](#reproduce-the-results),
[final results](#final-results), [external code, models and services](#external-code-models-and-services),
[team contributions](#team-contributions).

## Limitations of a static-RAG baseline -> what fixes them

| Limitation | Fix in this repo | Where |
|---|---|---|
| Retrieves once, fixed Top-K | Iterative loop: model can `request` symbols/queries each round | `adaptive.py` |
| Same context size for easy and hard bugs | Retrieval grows only when evidence is missing; stops when request finds nothing new | `adaptive.py` |
| Embedding-only search misses linked files | Exact symbol lookup + call-graph prefetch of callees (`--prefetch`) | `retrieval.py`, `adaptive.py` |
| No compression | 4 levels: full / trimmed / outline / signature (first docstring line always kept) | `compress.py` |
| No token budget | Pack under a budget: compress then drop lowest-priority chunks first; requested symbols are pinned | `budget.py` |
| No ordering | Callers before callees (or by score / most relevant last) | `sequencing.py` |
| Failing-test evidence missing | `run_failing_test` runs pytest in a temp copy with timeout; output added to bug report (`--run-test`). `Tools` class holds all six tools (`search_code`, `grep_symbol`, `read_function`, `get_callers`, `get_callees`, `run_failing_test`) | `tools.py` |
| One test case only | Deterministic generator: any number of cases, repo size, bug depth, distractors; executable fix check | `bench/generate.py` |

## Setup and configuration

* **Requirements:** Python 3.10+ and git. The core package has no required dependencies. Extras: `agent` (LangGraph),
  `ui` (FastAPI, uvicorn), `chroma` (ChromaDB, sentence-transformers), `dev` (pytest, ruff).
* **Install:** `pip install -e ".[dev,agent,ui]"`, then `pytest -q` (all tests run offline).
* **Live model:** `cp .env.example .env` and set `GROQ_API_KEY` (and optionally `GROQ_MODEL`, default
  `openai/gpt-oss-20b`, and `GROQ_REASONING_EFFORT`, default `low`). Never commit `.env`; API keys are removed from
  the environment of every test run.
* **Real bugs (dataset B):** `scripts/setup_env.sh` (needs `uv`) builds two Python 3.8 environments in `../m2-work` and
  rebuilds the 32 BugsInPy/thefuck repositories into `data/real/repos/` (git-ignored), checking that each bug fails
  before and passes after the maintainer's patch. Commands that run a real case's tests take
  `--env py38-pytest3=../m2-work/venv38old/bin/python --env py38-pytest6=../m2-work/venv38/bin/python`.

## Reproduce the results

| What | Command | Output |
|---|---|---|
| Dataset A (generated bugs), simulator and live tables | `scripts/run_m2_eval.sh` (offline); `OFFLINE=0 scripts/run_m2_eval.sh` (Groq) | `results/m2/` |
| Dataset B + stakeholder cases: baselines vs agent, every fix checked | `scripts/run_comparison.sh` (`LLM=sim` for an offline dry run) | `results/m2/compare/comparison.md` |
| Small planner (gpt-oss-20b) + large solver (gpt-oss-120b) | `adaptive-context cases --manifest data/real/thefuck.jsonl --cases thefuck-16,thefuck-17,thefuck-6,thefuck-8,thefuck-15 --systems agent_verify --llm groq --solver-model openai/gpt-oss-120b --check-fixes --rounds 8 --budget 4000 --max-verify 6 --env ... --save-runs results/final/runs --out results/final/solver` | `results/final/` |
| Fix-check validation on all 32 real bugs (no LLM) | `python -m adaptive_context.bench.audit --validate-fixcheck --bugsinpy ../m2-work/BugsInPy --env ...` | `results/fixcheck_validation.*` |
| Budget ablation (simulator) | `python -m adaptive_context.bench.budget_ablation` | `results/budget_ablation.json` |
| One bug end to end, with a log | `adaptive-context debug --case data/real/thefuck.jsonl:thefuck-16 --env ... --mode agent_verify --log-file run.log > run.json` | `run.json`, `run.log` |
| Web UI (live runs, saved-run replay, results page) | `adaptive-context ui --env ...` then open http://127.0.0.1:8000 | |

## Quick start

```bash
pip install -e ".[dev,agent]"      # optional LangGraph agent plus development tools
pytest

# scale test, offline (simulated LLM). 2000 cases ~ 1 min on 1 CPU; use --workers N for more
python -m adaptive_context.bench.run --n 2000 --workers 4 --miss 0.1
python -m adaptive_context.bench.run --n 300 --modules 300 --chains 400     # ~1500 chunks per repo
python -m adaptive_context.bench.run --n 500 --budget 300                   # watch compression trade-off

# real repo + real LLM (Groq)
cp .env.example .env               # add GROQ_API_KEY
python -m adaptive_context.cli debug examples/payment_bug --bug-report-file examples/payment_bug/bug_report.txt --mode baseline
python -m adaptive_context.cli debug examples/payment_bug --bug-report-file examples/payment_bug/bug_report.txt --mode adaptive

# real LLM on generated cases (rate limits apply)
python -m adaptive_context.bench.run --llm groq --n 30 --workers 1

# the agent with fix checks on the stakeholder's test cases (examples/payment_bug, examples/auth_bug)
adaptive-context debug examples/auth_bug --bug-report-file examples/auth_bug/bug_report.txt \
    --mode agent_verify --run-test test_auth.py

# baseline vs ours on the same bugs and model -> results/m2/compare/comparison.md (LLM=sim: offline dry run)
scripts/run_comparison.sh
SOLVER=openai/gpt-oss-120b scripts/run_comparison.sh   # small planner (gpt-oss-20b) + large solver for the agent

# small planner, large solver on one multi-file bug; the saved JSON can be replayed in the web UI
adaptive-context debug --case data/real/thefuck.jsonl:thefuck-16 --env py38-pytest3=<venv38old python> \
    --mode agent_verify --solver-model openai/gpt-oss-120b --max-tokens 4096 --rounds 8 --budget 4000 \
    --max-verify 6 --log-file results/agent_live/thefuck-16-solver.log > results/agent_live/thefuck-16-solver.json

# web UI: pick a stakeholder case or a benchmark bug, watch the live log, see one diff per changed file;
# "Saved run (replay)" shows a finished run instantly, "Results" shows results/m2/compare/comparison.md
pip install -e ".[agent,ui]"
adaptive-context ui --env py38-pytest3=<venv38old python> --env py38-pytest6=<venv38 python>   # http://127.0.0.1:8000
```

`agent_verify` proposes the fix as `fix` plus `other_changes` (every other function or file that needs the same or a
related change), applies all of them in a temporary copy and reruns the failing test and the related test files.
If a sibling implementation's test still fails, the check names that function so the next diagnosis can add it.

Benchmark systems: `static_k3` (baseline), `static_wide` (static, Top-10: does "just retrieve more" win?),
`adaptive` (LLM-driven requests), `adaptive_graph` (requests + callee prefetch).
Metrics: file/function accuracy with Wilson 95% CI, grounded accuracy (right answer AND evidence in context),
fix check (patched line is run against the failing test), tokens, LLM calls, retrievals, latency, failures, accuracy by bug depth,
paired counts.

## Results seen while building (simulated LLM, miss rate 10%)

| run | static_k3 | static_wide | adaptive | adaptive_graph |
|---|---|---|---|---|
| 2000 cases, ~126 chunks/repo: func acc | 0.184 | 0.227 | 0.898 | 0.894 |
| ... mean tokens/case | 633 | 1519 | 2583 | 1464 |
| 300 cases, ~1484 chunks/repo: func acc | 0.187 | 0.203 | 0.913 | 0.903 |
| ... mean tokens/case | 624 | 1509 | 2772 | 1730 |

Budget sweep (500 cases, no noise): accuracy stays 1.00 down to a 600-token budget, then falls to ~0.55 at 300 tokens
(compression hides the evidence). Tune `--budget` per model.

## Read this before quoting numbers

* **The offline LLM is a simulator** (`sim.py`). It follows the call chain and compares docstring vs `return` line; it never sees ground truth.
  It measures how well *context management* delivers evidence, not how smart a real model is. Real numbers need `--llm groq` runs.
* The ~0.9 ceiling is the simulated 10% miss rate, not a pipeline limit.
* Generated bugs use docstring contracts versus return lines. The repository also includes BugsInPy/thefuck manifests,
  a PySnooper pilot and controlled lexical-mismatch cases; their measurements remain separate from simulator results.
* Token counts are a 4-chars-per-token estimate in sim mode; Groq runs use the API's usage numbers.
* Chroma comparison results are in `results/deep/`. The native implementation rejects repeated chunk IDs in some snapshots;
  the documented last-definition preprocessing variant is a separate experiment. Chroma requires `.[chroma]` and a model download.
* Deep's live stakeholder Groq reference remains `not_run` until a key is configured; its null scores are not model failures.
* Synthetic fix verification remains restricted. Real-repository `fixcheck.py` supports functions, lines, imports and diffs,
  and executes patched code in temporary copies with a timeout; this is not a security sandbox.

## Final results

Live runs on Groq; every number below comes from a file in `results/`.

* **Dataset B + stakeholder cases (8 bugs, gpt-oss-20b, same index, model and fix check for every system)**,
  [`results/m2/compare/comparison.md`](results/m2/compare/comparison.md): the agent's fix passes the failing test and
  its related tests on 4 of 6 real bugs, against 0 of 6 for static Top-3, static Top-10 and the adaptive loop.
  All systems pass both stakeholder cases. The agent uses about 20x the tokens of static Top-3.
* **Small planner + large solver** ([`results/final/solver/`](results/final/solver/), runs in
  [`results/final/runs/`](results/final/runs/)): with gpt-oss-20b gathering evidence and gpt-oss-120b writing the fix,
  3 of 5 multi-location bugs pass (thefuck-16, -8, -15). thefuck-16 is fixed across `bash.py` and `zsh.py` with
  16,006 tokens in 98 s, against 58,592 tokens and 365 s with gpt-oss-120b alone
  ([`results/agent_live/m2e-16-120b.json`](results/agent_live/m2e-16-120b.json)). thefuck-6 and thefuck-17 fail
  with both setups ([`results/final/solver-120b/`](results/final/solver-120b/)); on thefuck-8 and -15 the agent
  changed one of the two functions the maintainer changed.
* **Multi-file bugs:** 1 of the 2 in the benchmark is solved (thefuck-16); the stakeholder's target was 3.
* **Fix-check validation (no LLM):** the maintainer fix passes and the unchanged code is rejected on all 32 real bugs
  ([`results/fixcheck_validation.md`](results/fixcheck_validation.md)).
* **Evidence audit:** BM25 puts a buggy function in the top 3 for 11 of 32 real bugs ([`results/deep/`](results/deep/)).

## External code, models and services

| Kind | What | Used for |
|---|---|---|
| Service | Groq Chat Completions API (OpenAI-compatible, function calling) | All live runs |
| Models | `openai/gpt-oss-20b` (main model, the stakeholder's baseline model), `openai/gpt-oss-120b` (solver, one demo run) | Diagnosis and fixes |
| Model (optional) | `all-MiniLM-L6-v2` via sentence-transformers and ChromaDB | Chroma retriever and the stakeholder-reference comparison |
| Framework | LangGraph `StateGraph` | The agent |
| Libraries | FastAPI, uvicorn, python-multipart (web UI); pytest, ruff (tests); uv (test environments) | |
| Data and external code | BugsInPy (thefuck, PySnooper bugs; the thefuck repositories are cloned, not vendored); the stakeholder's `payment_bug` and `auth_bug` from [YB-Yottabyte/adaptive-context](https://github.com/YB-Yottabyte/adaptive-context) | Datasets B, stakeholder cases |
| AI assistance | Disclosed per member in [`docs/AI_ASSISTANCE.md`](docs/AI_ASSISTANCE.md); traces in [`docs/ai_traces/`](docs/ai_traces/) | |

## Team contributions

Pull-request links go to GitHub; file links are in this repository. Each member checks and completes their own row.

| Student | GitHub | Specific contributions | Supporting evidence |
|---|---|---|---|
| Prem Mahendra Pagare | [prempagare07](https://github.com/prempagare07) | Milestone 2 setup and task split; LangGraph agent with native tool calling (`agent_graph.py`, `llm.py`, `tools.py`, `cli.py`); multi-file fix check with related-test regressions and the repair loop (`multifix.py`); small-planner / large-solver agent; stakeholder `auth_bug` case; baseline-vs-agent comparison pipeline (`bench/run_cases.py --check-fixes`, `bench/compare.py`, `scripts/run_comparison.sh`) and its live runs; web UI port with saved-run replay and results page; stakeholder coordination; report Sections 1, 2, 3.5, 4.1, 5.3 | PRs [#5](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/5), [#17](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/17), [#18](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/18), [final-phase commit](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/commit/aefd66e); [`docs/m2_tasks/`](docs/m2_tasks/); [`results/m2/compare/`](results/m2/compare/), [`results/final/`](results/final/), [`results/agent_live/m2e-16-120b.json`](results/agent_live/m2e-16-120b.json); [`docs/report/section1_stakeholder.md`](docs/report/section1_stakeholder.md), [`section2_system.md`](docs/report/section2_system.md); [`docs/ai_traces/prem.md`](docs/ai_traces/prem.md) |
| Yadnesh Surendra Deshpande | [yashpy](https://github.com/yashpy) | Initial adaptive-context system (adaptive retrieval loop, compression, sequencing, token budget, tools, generated-bug benchmark); context manager: whole-prompt token budget, pinned requests with eviction notes, compression, ordering, statement-boundary chunking, import-aware lookup (`budget.py`, `compress.py`, `sequencing.py`, `chunking.py`, `retrieval.py`, `adaptive.py`); budget ablation and name-ambiguity study; reviewed and merged PRs #6 to #15; web UI with Docker/Render deployment; Debug Quest poster game on GitHub Pages; report finalization | [initial system](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/commit/6ffa0c0), [import-aware lookup](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/commit/17a04fd), [pinning](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/commit/1a7f1a4), [eviction notes](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/commit/e9a7e41), [whole-prompt budget](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/commit/603211f), [ablation + ambiguity](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/commit/b2701a2), [GitHub Pages](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/commit/ea8ce31); PR [#3](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/3); [`UI-changes` branch](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/tree/UI-changes); [`docs/game/`](docs/game/); [`results/budget_ablation.json`](results/budget_ablation.json), [`results/name_ambiguity.json`](results/name_ambiguity.json); [`docs/report/section5_failure1.md`](docs/report/section5_failure1.md); [`docs/ai_traces/SESSION_SUMMARY.md`](docs/ai_traces/SESSION_SUMMARY.md) |
| Deep Nayak | [Deep-nayak007](https://github.com/Deep-nayak007) | Datasets, baselines and evidence validation: reproduced all 32 BugsInPy/thefuck bugs and 2 of 3 PySnooper candidates; authored and validated eight controlled multi-file lexical-mismatch cases; built the LLM-free BM25 evidence audit, reproduction summaries and verified-only manifests; implemented the stakeholder-baseline (Chroma) adapter and BM25–Chroma retrieval comparisons, including the labeled last-definition input variant; hardened explicit-function and class-qualified method parsing, malformed-capture handling, redacted timeout/launch diagnostics and manifest/report fingerprints; added regression tests and published integration checks; drafted report Sections 3.1, 6 and 7. The live stakeholder-reference Groq run remains `not_run`. | PRs [#7](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/7), [#10](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/10), [#13](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/13), [#14](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/14); [implementation handoff](docs/report/deep_handoff.md); [dataset reproduction evidence](results/deep/datasets.json), [controlled-case validation](results/deep/controlled/validation.jsonl), [retrieval experiments](docs/report/deep_experiments.md), [final adapter checks](results/deep/nov8_submission/README.md); report [Section 3.1](docs/report/section3_1_datasets_baselines.md), [Section 6](docs/report/section6_remaining_work.md), [Section 7](docs/report/section7_contributions.md) |
| Karthik Venkata Sai Reddy Kunduru | [kkundur1](https://github.com/kkundur1) | Evaluation harness: systems factory, case runner, aggregation and validation, results reporting, one-command evaluation script; baseline fixes; MCP server; Phase 4 plan and response cache; Dataset A live and simulator runs; Milestone 2 report assembly | PRs [#2](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/2), [#4](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/4), [#8](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/8), [#9](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/9), [#11](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/11), [#12](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/12), [#15](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/15), [#16](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/16); [`scripts/run_m2_eval.sh`](scripts/run_m2_eval.sh); [`docs/MCP_SERVER.md`](docs/MCP_SERVER.md) |
| Tanay Amit Parikh | [Tanay126](https://github.com/Tanay126) | Real-repository fix checker (`fixcheck.py`) with maintainer and negative-control validation on all 32 bugs; thefuck-5 case study; integrated agent verification test; slides | PR [#6](https://github.com/TEAM16-AgenticAI-Project/Adaptive-Context-for-LLM-Based-Software-Debugging/pull/6); [`results/fixcheck_validation.md`](results/fixcheck_validation.md), [`results/fixcheck_case_thefuck-5.txt`](results/fixcheck_case_thefuck-5.txt); [`scripts/fixcheck_case_study.py`](scripts/fixcheck_case_study.py); [`docs/report/section4_fixcheck_case.md`](docs/report/section4_fixcheck_case.md), [`section5_failure2.md`](docs/report/section5_failure2.md) |

## Layout

```
src/adaptive_context/
  chunking.py retrieval.py compress.py budget.py sequencing.py protocol.py
  baseline.py adaptive.py agent_graph.py fixcheck.py llm.py sim.py cli.py models.py tokens.py
  multifix.py (multi-location fixes + test oracle) logs.py webui/ (web UI)
  bench/generate.py bench/run.py bench/audit.py bench/stakeholder_baseline.py
tests/test_core.py        examples/payment_bug/ examples/auth_bug/ (the stakeholder's test cases)
```

## Current implementation and remaining work

* Both the plain adaptive loop and the LangGraph agent with native tool calls are implemented.
* Real-repository fix checking and maintainer/negative-control validation are implemented.
* Real and controlled datasets, evidence audits and retrieval comparisons are available. The live comparison covers
  8 bugs (results above); the remaining real bugs and the live stakeholder-reference (Chroma) run are not done, limited
  by the Groq free tier's daily token cap.
* `run_failing_test` uses a temp copy and timeout, which is not a security sandbox. Only run tests from repos you trust.

## Mapping to the Milestone 2 design

| Design item | Code |
|---|---|
| Code index (AST chunks, symbols, call graph) | `chunking.py`, `retrieval.py` |
| Tools (`search_code`, `grep_symbol`, `read_function`, `get_callers/callees`, `run_failing_test`) | `tools.py` (index tools + pytest in a temporary copy) |
| Agent loop (plan, act, update context, diagnose) | `adaptive.py` (plain loop), `agent_graph.py` (LangGraph + native tool calls) |
| Context manager (compression, sequencing, budget) | `compress.py`, `sequencing.py`, `budget.py` |
| Baseline | `baseline.py` |
| Fix verification | `fixcheck.py`, `bench/audit.py --validate-fixcheck` (real cases), `bench/generate.py:verify_fix` (synthetic) |
| Eval runner | `bench/run.py` (generated cases); `bench/run_cases.py` (real and stakeholder cases, `--check-fixes`); `bench/compare.py` |

See `docs/report/section6_remaining_work.md` for remaining evaluation and submission work.
