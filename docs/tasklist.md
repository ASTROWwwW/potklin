# Task list

The one place that tracks work to its validation. States: **todo**, **doing**, **implemented**, **tested** (offline
tests, plus real containers where stated), **model** (validated on a real model), **blocked**.

A scripted-model test proves what the runtime does, not that a real model does better.

## Audit of the code at 1.0.0rc2

| Modules | Use |
|---|---|
| `mission`, `execution`, `checkpoint`, `checks`, `core`, `mods` and the file, search and document tools, `ollama`, `context_policy`, `profile`, `__main__`, `ui` | runtime reached by `potklin` |
| `browser_session`, `browser_agent`, `decompose`, `memory`, `semantic`, `sandbox`, `git_actions`, `github_actions`, `desktop`, `desktop_actions` | only through the experimental `python -m potklin.commands`; not part of a mission |
| `workflows` | its dependency ordering now validates plans; its parallel executor is used by probes only |
| `scheduling`, `accelerators`, `advanced_lab`, `browser` | probes and tests only |
| `hierarchical`, `adaptive` | removed after their capabilities moved: planning and per-step runs to the orchestrator, bounded escalation to `auto`, the developer-supplied verifier to `Orchestrator(verifier=...)`, the live probe to `scripts/orchestrator_probe.py`. `decompose` (recursive tree, depth 3) stays behind `potklin.commands`; the orchestrator splits a failed step once |

`ui` still calls the engine directly and does not go through the orchestrator.

## Work

| # | Work | State | Evidence and limits |
|---|---|---|---|
| 1 | Baseline | tested | 189 tests on Windows at `0b0a734` |
| 2 | Verdict: no `verified` without finished review, intact checkpoint and unexplained-change check | tested | `tests/test_verdict.py` |
| 3 | Docker sandbox | tested | real containers on Windows and Linux CI; Linux mount-swap test needs the CI result |
| 3 | Isolated missions: rehearsal, apply, undo, recover | tested | crash points simulated, not by killing the process |
| 3 | Windows Sandbox, bubblewrap, macOS sandbox backends | todo | Docker is the only isolating backend |
| 4 | Resumable runs | tested | the run is recorded before its first check |
| 2 | Success only after completion; a run out of budget or stalled is partial even without review | tested | `tests/test_proof_binding.py` |
| 3 | Proof replayed on the files to bring back and bound to the exact workspace state | tested | dependency folders compared by size and date; a program that ignores the lock can still write during apply, which is detected, not prevented |
| 3 | Sandbox image pinned by identifier; only labelled Potklin containers removed | tested | |
| 5 | Planning and bounded subdivision | tested | scripted model only; effect on success unmeasured. Depth: 6 steps, each split once (36 leaves at most). A step is `reported`, never verified; it needs observed activity |
| 3 | Mission ceilings: wall-clock time and workspace growth, across resumes | tested | disk is sampled every 2 s, so overshoot is possible; space outside the workspace is not counted |
| 6 | Repair and failure signatures | tested | scripted model only |
| 7 | Runtime-kept record of omitted steps | tested | |
| 7 | Structured working memory | tested | history unchanged between compactions; superseded reads leave first; observed facts kept apart from model notes. On a scripted 45-step mission, prompt characters a prefix cache cannot reuse fall 82-83% against 1.0.0rc2 (`scripts/context_probe.py`); a proxy, not latency. Effect on success unmeasured |
| 7 | Incremental project index: `coding.overview`, `find_symbol`, `references`; map given to the planner | tested | on the Python standard library (1155 files, 15.6 MB): 14.3 s cold, 1.1 s unchanged, 935-character symbol answer. Python is parsed, other languages are matched by line. Each tool call runs twice for its reread check. Use by a real model unmeasured |
| 7 | Context-size study on the real model, semantic retrieval | todo | |
| 8 | Per-call telemetry: engine durations, tokens, rates, context size, RAM and VRAM, tool and check time, planning and review cost, by attempt | tested | memory is sampled after each call, not at its peak. See the real-model observations |
| 8 | Streamed replies with a timeout that says how far the reply got | tested | scripted streams; see real-model observations |
| 8 | Why decode fell to 4 t/s | model | the engine's automatic placement overfills video memory held by other applications; 4.8 against 33.4 t/s, interleaved, two rounds. [Diagnosis](inference-diagnosis.md) |
| 8 | Adaptive resource manager (`--adaptive`) | model | two real missions chose the measured `num_gpu=20` (150 s and 171 s, against a 681 s timeout). After the fourth review, a real-engine check: one load, 32.8 and 33.9 t/s, released only its own model. It never unloads another client's model and releases its own after a mission. Collapse, timeout and crash reactions tested on a simulated engine only. Idle-machine behaviour unmeasured |
| 8 | Engine crash on load (`CUDA error: shared object initialization failed`) | todo | seen twice, not reproduced, cause unknown |
| 8 | Light graphics on the Intel GPU | blocked | needs the owner's authorisation to change graphics settings |
| 8 | Backend interface, llama.cpp comparison, speculation, Intel accelerators for auxiliary work | todo | |
| 9 | Skills: metadata first, deterministic selection, opt-in `--skills`, user folders, candidate and disabled states | tested | 4 built-in packs. Their authors know the evaluation tasks: only unseen tasks can show a gain. No effect measured |
| 9 | Memory: kind, project scope, source, date, correction, expiry; opt-in `--memory`; `remember`, `memories`, `forget` | tested | only user notes and runtime records of verified runs are written; lexical retrieval; no effect measured |
| 10 | Teacher and student without changing weights: consented redacted export, candidate skill, evidence-gated promotion | tested | no teacher consulted, no promotion run; sending to a teacher stays a manual act of the user |
| 10 | Training (SFT, LoRA, distillation) | todo | waits for verified trajectories and a baseline |
| 4 | Run record: decisions, per-attempt checks, errors, changed files, budgets (`potklin show`) | tested | |
| 11 | Browser, desktop, documents, Git and GitHub actions as mission tools; conversation continuity | todo | read-only `coding.git` and `documents.html` are mission tools today |
| 12 | Paired comparison harness: 1.0.0rc2, `standard`, `auto`, `deep`, each with or without skills, coverage or memory; false proofs, tokens, time to a correct verified result | tested | `scripts/compare_engines.py`, scripted rows only. The memory variant needs notes written independently of the tasks, which do not exist yet |
| 12 | The campaign itself | blocked | the readiness check refuses: other applications hold video memory and load the processor |
| 12 | At least 500 varied scenarios and the baselines A to E | todo | |
| 3 | Proof integrity: changed tests, output and file caps, left-over processes, credential files, labelled containers | tested | a POSIX child that opens a new session escapes the host cleanup; total disk use of a mounted copy is not capped |
| 2 | Requirement coverage (`--coverage`): code-extracted requirements, independent cases before execution, screening, closed-input property, hidden from the agent, lowers verdicts only | model | real model, six unseen tasks: 0 of 5 references rejected, 4 of 5 broken versions detected, 2 of 6 fully covered, one with no usable case. First version rejected 6 of 7 references. Effect in agent missions unmeasured; methods not handled. [Measurements](coverage-evaluation.md) |
| 8 | Campaign benches under the memory watch | tested | `tests/test_bench_watch.py`, injected readings only; the other probe scripts are not covered. Would it have prevented the host stopping a bench on 2026-12-01: not known |
| 13 | Self-review of the coverage and memory-watch code (same author, **not independent**) | tested | `tests/test_coverage_selfreview.py`. Correct code could be rejected (derived cases, generators); files written while the criteria ran did not lower a verdict; a shortage while writing criteria or a plan crashed the command; the isolated replay left the watch; one sensor error ended the watch. All reproduced, then fixed. An independent pass is still missing |
| 8 | Memory watch for the whole mission: thresholds, drop reply, kill command, release, suspend and resume | tested | injected readings; Windows counters read live; not yet triggered on a real shortage |
| 13 | Second pass of the fourth review | tested | 12 of 13 fixes held; it found 2 high (model ownership, secrets in code) and 4 medium and a quadratic expression, all reproduced and fixed. Those fixes and the coverage and watch code have had no independent pass |
| 13 | Fourth independent review (all code written after the third) | tested | 4 high and 9 medium defects, no critical one; each reproduced in `tests/test_review_four.py` and fixed. The fixes themselves have had no further independent pass |
| 13 | Prompt injection: capability tests and auto-running files | tested | an injected model can still write wrong content to any writable path |
| 13 | Packaging, hardware diagnosis, licence choice (owner's decision) | todo | |

## Real-model observations, 2026-11-30, desktop in use

- Sandboxed mission, automatic placement: `failed`, reply timeout (300 s limit) after the check had passed; nothing
  was brought back. Instrumented repeat: decode about 3.5 t/s; stopped once the cause was measurable.
- Same mission with `--adaptive`: `verified`, applied, 150 s. **A hidden oracle rejected the result** (`-1s`
  accepted): a false proof, with the review pass on. A rerun with a 16K starting context did the same.
- Placement campaigns: see [inference diagnosis](inference-diagnosis.md).
- Streamed tool calls work with the real server.

## Known limits

- Without `--isolate`, a command that changes files under `node_modules`, `venv` or cache folders is not detected.
- Interrupted external effects of a command (network, files outside the workspace) cannot be undone or detected.
- Files that run by themselves are protected from the file tools only; a command can still create them, which makes the
  result partial.
- On Windows, link creation needs a privilege, so some link tests are skipped there.
