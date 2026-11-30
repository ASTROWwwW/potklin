# How good are the criteria the model writes?

`scripts/coverage_eval.py` measures `--coverage` apart from any agent run: the model writes criteria from broken
starting files, as in a mission, and they then judge the broken code and a reference solution. Model
`huihui_ai/Qwen3.6-abliterated:35b-a3b`, `--adaptive`, context 16384, temperature 0, one run per task, desktop in use.

## First version of the screening, 2026-11-30

Held-out and fresh agent tasks. 7 of 12 had a documented top-level function; the other 5 expose methods, which
coverage does not handle.

| | Result |
|---|---|
| Broken code rejected | 7 of 7 |
| **Reference solution rejected** | **6 of 7** |

Unusable. Reading the disagreements showed bad criteria, not bad references, in most cases: two arguments written
where the function takes one list; a parameter that needs a function, which data cannot express; `...` written as a
value; a module constant the model could not see; an integer expected from a function whose docstring does not say it
returns a dictionary; wrong arithmetic in expected values; and a few debatable expectations.

On the case that motivated coverage (not evidence of generalisation), 24 cases rejected the delivered code, and also
rejected the hand-corrected code: the model had computed 4515 seconds for "1h15m".

## After the added screening, 2026-12-01

Added: calls must bind to the signature; placeholders and callable parameters are rejected; module constants are
shown; a return type the existing code does not produce is not enforced; and a third call must reach each outcome
again without seeing the proposed one.

These changes were designed from the tasks above, so only unseen tasks count. Six were written before any criteria
were generated for them (`scripts/coverage_unseen.py`).

| Task | Requirements | Cases kept | Reference | Broken code |
|---|---|---|---|---|
| slug | 2 | 0 | not assessed | not assessed |
| clamp | 3 | 6 | incomplete, no failure | rejected |
| chunks | 5 | 7 | passed | rejected |
| hexcolor | 3 | 17 | passed | rejected |
| dedupe | 3 | 2 | incomplete, no failure | **not detected** |
| leap | 3 | 7 | incomplete, no failure | rejected |

- Reference rejected: **0 of 5** judged tasks.
- Broken code detected: **4 of 5** judged tasks, 4 of 6 overall.
- Every requirement covered: 2 of 6.

The screening now throws away much more: it traded false rejections for missing coverage (one task with no usable
case, three incomplete). An incomplete coverage keeps a result from being `verified`.

**What this does not show.** Six small tasks written by the author of the mechanism, one run each. It says nothing
about how often coverage would stop a false proof in real agent missions, and the same model writes the criteria and
does the work, so they can share a blind spot.

**Not measured.** The re-run on the in-sample tasks and on the motivating case was stopped by the host when the
system ran critically low on memory while the session was idle. The cause of the shortage was not established. The
benches did not use the memory watch then; they do now.

## Changes after this measurement

**The table above measures commit `4c4d26b`, not the current code, and was not re-run.** A later review by the same
author changed the screening:

- A derived closed-input case now leaves out damage that may be legitimate: a sign or outer blanks the docstring or an
  accepted example allows, and the repetition of a plain number or word. The confirmation call is now shown the
  derived cases too and drops one when it finds that the damaged input returns a value.
- A generator is judged by what it yields. Functions with a required keyword-only argument are not judged.

These can change both false rejections and detection.

## The motivating false proof, without a model

The delivered `parse_duration` passes each part to `int()`, which accepts signs, surrounding whitespace,
underscores and non-ASCII digits. Its docstring says "Raise ValueError for an empty string or anything else". A
reference written from that sentence disagrees with the delivered code on 236 of 16115 inputs. In every one of them
the reference expects `ValueError`, the code returns a number, and the input holds such a character: **the code is
wrong, not the test**. A copy that accepts only ASCII digits disagrees on none.

With the current derived cases and two accepted examples written by hand, the delivered code fails 6 of 10 and the
corrected copy none. This shows the property still separates these two versions; it says nothing about the examples
a model would write.
