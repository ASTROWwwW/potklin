# Using the agent

The agent works on one workspace with a local Ollama model. You decide what it may do and what counts as success.

## Install

```sh
python -m pip install .        # Python 3.12 or newer, no runtime dependency
potklin doctor                 # is Ollama reachable and is the model installed?
```

`--model` selects the model. Global options (`--workspace`, `--model`, `--context`, `--journal`) go before the subcommand.

## Run a mission

A read-only question needs nothing else:

```sh
potklin --workspace path/to/project mission "Where is the retry delay computed?"
```

To let it fix something and prove it, declare the commands it may run in a JSON file kept outside the workspace:

```json
{ "test": ["python", "-m", "unittest", "discover", "-s", "tests"] }
```

```sh
potklin --workspace path/to/project mission "Fix the failing test" \
  --allow-write --commands ~/commands.json --allow-exec \
  --check command:test --protect tests --rollback-on-failure
```

| Option | Effect |
|---|---|
| `--allow-write` | create, edit, rewrite and move files |
| `--allow-delete` | also delete files |
| `--only GLOB` | nothing outside these paths may be written by the file tools (repeatable) |
| `--protect GLOB` | these paths are read-only; any change to them, including by a command, voids the result (repeatable) |
| `--commands FILE` | commands the model may start by name; it never writes a command line |
| `--allow-exec` | required with `--commands` |
| `--command-timeout S` | per command, default 120 seconds; the whole process tree is killed |
| `--check SPEC` | acceptance criterion (repeatable) |
| `--holdout SPEC` | criterion the model never sees, run once at the end; needs at least one `--check` (repeatable) |
| `--rollback-on-failure` | undo the file writes on any outcome other than `verified`, `partially_verified`, `checks_passed_non_discriminating` or `model_finished_unverified`, including Ctrl+C |
| `--mode MODE` | `standard` (default): one attempt. `auto`: one attempt, then a plan and repairs only if it fails. `deep`: plan first, with thinking. `fast`: one short attempt |
| `--max-minutes N` | wall-clock ceiling of the whole mission, kept across resumes; default 60. Past it nothing more runs, verification included |
| `--max-disk-mb N` | how much the workspace may grow before the mission is stopped; default 2048. Measured every 2 s while a command runs, so a fast writer can overshoot it |
| `--steps N` | model replies for the whole run. Default: 20 (`standard`), 8 (`fast`), 50 (`auto`, `deep`) |
| `--isolate` | work on a copy of the workspace; see [Isolated missions](#isolated-missions) |
| `--sandbox IMAGE` | run the declared commands in this local Docker image; implies `--isolate` |
| `--no-review` | skip the review pass. By default, once the checks pass after a write, the model is asked one time to recheck every stated requirement; missions take about twice as long. See the measured effect in [agent-eval.md](agent-eval.md) |
| `--profile FILE` | read the mission scope from a file kept outside the workspace |
| `--think` | let the model reason before each reply; slower |

A holdout is the defence against a model that satisfies the visible test without solving the problem. Keep its
test file outside the workspace, so the model cannot read it. A command named only by `--holdout` is hidden from the
model and cannot be started by it:

```json
{ "test": ["python", "-m", "unittest"], "secret": ["python", "/home/me/holdout/test_edge_cases.py"] }
```

Check kinds: `exists:path`, `absent:path`, `contains:path::text`, `sha256:path::hex`, `command:name`.
The model sees the kind and target of each check, never the expected text or hash. It does see the output of a failing command.

## Profiles

A profile keeps a project's scope in one file so the command stays short. Store it outside the workspace; a profile
inside the workspace is refused, so a project you cloned cannot ship one.

```json
{
  "only": ["src"],
  "protect": ["tests"],
  "commands": { "test": ["python", "-m", "unittest", "discover", "-s", "tests"] },
  "check": ["command:test"],
  "rollback_on_failure": true
}
```

```sh
potklin --workspace path/to/project mission "Fix the failing test" --profile ~/profiles/project.json --allow-write --allow-exec
```

Allowed keys: `mods`, `only`, `protect`, `check`, `holdout`, `commands`, `steps`, `command_timeout`,
`rollback_on_failure`, `review`, `mode`, `isolate`, `sandbox`, `max_minutes`, `max_disk_mb`. A profile cannot grant a permission: `--allow-write`, `--allow-delete` and
`--allow-exec` exist only on the command line. Lists given on the command line are added to the profile's; a single value
on the command line wins. Declare commands either in the profile or with `--commands`, not both.

## Skills and memory

Both are off unless asked for, and neither grants any permission.

`--skills` adds at most two procedures whose trigger words the request contains, among those whose tools the mission
has. `potklin skills` lists them. Add your own with `--skills-dir`, a folder of `name/SKILL.md` files kept outside the
workspace: a skill there replaces a built-in one of the same name, and `status: disabled` or `candidate` keeps it from
being loaded. Whether the built-in skills help a real model has not been measured.

`--memory` shows the model dated notes for this project: your preferences, then the notes matching the request. After a
`verified` run it records what the runtime observed (request, files changed, checks passed). Nothing the model says is
ever stored.

```sh
potklin --workspace path/to/project remember "Tests run with unittest, not pytest" --kind project
potklin --workspace path/to/project memories
potklin --workspace path/to/project remember "Tests now run with pytest" --replaces <id>
potklin --workspace path/to/project forget <id>
```

## Adaptive placement

`--adaptive` fits the number of GPU layers and the context to the video memory free when the model loads, keeping
`--vram-reserve-mb` (default 1024) aside, and reconfigures between requests when decode speed collapses. It uses the
profiles measured by `scripts/placement_ab.py` (`--profiles`, default next to the journal) and estimates otherwise.
It unloads only a model it loaded, and releases it when the mission ends. If another program already holds the model,
it does not count that memory as free.
`potklin doctor` shows whether the machine is idle enough to benchmark. See
[the diagnosis that motivated it](inference-diagnosis.md). It is off by default until measured on more conditions.

## Requirement coverage

Passing your checks does not show that the stated requirements are met. `--coverage` (with `--allow-exec` and declared
commands) adds this, before the agent acts:

1. requirements are extracted by code: every sentence of the docstrings of the Python functions in scope (the `.py`
   files named by `--only`, else by the request), plus the sentences of the request;
2. the model writes input and expected outcome cases for them in two separate passes, one ordinary and one hostile,
   seeing signatures and docstrings but never the implementation. Cases are data run by a fixed harness; no generated
   code is executed;
3. cases that are ill-formed or contradict each other are dropped, and a set that a stuck function would pass is
   reported as weak. When a docstring says that anything else raises, accepted inputs are damaged (signs, padding,
   trailing text, repetition) and must raise;
4. after the mission they run under the same sandbox and limits. The agent never sees them and cannot change them.

`verdict.coverage` is reported apart from `verdict.checks`: `passed`, `incomplete` (some requirement has no usable
case), `failed`, or `not_assessed`. **Coverage can only lower a verdict.** A failed case gives `requirements_failed`,
is never retried, and never rolls your files back: the criteria come from a model and can be wrong, so read the
`failed` list. Request sentences that no function call can show are listed as `unchecked_request`. Only top-level
documented Python functions are covered. The code under test runs in the same process as the harness, so hostile
code could forge its report, as with any in-process test.

## Memory watch

Missions watch memory every 5 seconds until they end (`--no-watch` turns it off): free memory, free commit, video
memory, shared GPU memory and pages read back from disk. Two readings in a row below a threshold change the level; it
takes three better ones to leave it. At the critical level (`--min-commit-gb`, default 1.5, `--min-ram-gb`, default 2)
the reply in progress is dropped, a running command is killed, and before the next request the model loaded by
`--adaptive` is released and the mission waits up to 60 s. If memory stays low, or turns critical a third time, the
mission is `suspended`: nothing is judged, and `potklin resume` continues it. A shortage met while criteria or a plan
are being written suspends the same way, and the replay of an isolated result stays under the watch.
`result.memory_watch` reports the extremes, level changes and failed readings.

**Limits.** A reply can only be dropped between chunks: nothing interrupts a model load or the reading of a prompt,
which is when memory rises; the request timeout applies there. Without `--adaptive`, the engine keeps the model
loaded. The watch has never been triggered by a real shortage.

The campaign benches (`coverage_eval`, `agent_eval`, `compare_engines`, `placement_ab`) use the same watch: they
refuse to start under any memory pressure, stop with exit code 3 and the reason, and keep the rows already written.
`compare_engines` also watches from the parent process and kills a running cell, since the 1.0.0rc2 checkout has no
watch. The other probe scripts are not covered.

## Large projects

With the `coding` mod the model has `coding.overview` (a bounded map of a folder with main definitions),
`coding.find_symbol` and `coding.references`. The index is built on first use, kept in the journal database, and only
files whose content changed are parsed again. It skips secrets, dependency and build folders, and files over 512 KiB.
Python is parsed; JavaScript, TypeScript, Lua, Go, Rust, Java, C#, Kotlin and C/C++ definitions are matched line by
line, so some are missed. References are textual.

## Planning, repair and resume

In `auto`, a task that succeeds directly costs no extra model call. After a failed attempt the model is asked for a
plan of at most six steps. A plan is accepted only if it is acyclic and has no repeated goal, and it orders work
without granting anything: a step can only have fewer permissions than the mission. A step is never marked done: at best it is
`reported`, which needs something the runtime saw (a successful tool call, and a changed file for a step meant to edit).
A report with nothing behind it counts as unmet. Only the final checks decide success. A step the model cannot finish
is split once, so a plan has at most two levels and 36 leaf steps, within the step budget. All steps share one diff, one rollback, one baseline and one fingerprint of the protected files. What a
step reports is passed on as the model's claim, not as a fact. The run stops when the same failure appears twice, when
the budget is spent, or after two repairs. A failed holdout is never retried, because retrying would leak it.

These modes are covered by scripted tests. Their effect on success rate with a real model has not been measured.

```sh
potklin runs
potklin --workspace path/to/project resume <run> --allow-write --commands ~/commands.json --allow-exec
```

An interrupted run keeps its plan, finished steps and budget in the journal. Resuming asks for the same permissions
again and the same command file. The unfinished step's file writes are undone first. Resume then refuses if a command
may have run during that step, or if the workspace differs from the saved state, and lists the files. With
`--accept-changes` it continues, but if files differ the run can no longer end `verified`, protected files keep their
original fingerprint, and rollback stops at the accepted version.

## Isolated missions

With `--isolate` the mission works on a copy. Secrets (`.env`) are not copied. A `verified` result is brought back
only after its checks and holdout pass again on a fresh copy of your workspace holding just the changed files. The
file checks run there before any command, so a generated file cannot satisfy them, and a replay that creates or changes
a file other than a test cache is rejected. The proof is tied to that exact state: bringing back is refused if any file
of your workspace, any file of its dependency folders (compared by size and date) or any proposed file differs from
what was proven. A change made while the files are being written withdraws the verdict. One Potklin at a time may write
a workspace; other programs are not locked out. Bringing back is all or nothing and keeps backups. Anything not `verified` stays aside for you to inspect.
`--apply never` always keeps it aside.

```sh
potklin apply <stage>      # bring back a result you inspected
potklin undo <stage>       # restore what the workspace held before
potklin recover <stage>    # finish going back after a crash during apply or undo
potklin discard <stage>    # delete the copy and its backups
```

A staged copy separates file changes. It does not stop a command from writing elsewhere on your machine: only
`--sandbox` does. Changes under `.git`, `node_modules`, `venv`, `.venv` and cache folders are never brought back.
The copy is limited to 100 000 files and 2 GiB.

## Sandbox

```sh
docker pull python:3.12-slim
potklin --workspace path/to/project mission "Fix the failing test" --allow-write \
  --commands ~/commands.json --allow-exec --sandbox python:3.12-slim --check command:test --protect tests
```

Potklin's containers are named `potklin-*`, labelled `io.potklin.sandbox=1`, join no network, create no volume and are
removed after each command. Potklin never starts Docker itself: starting Docker Desktop also restarts any container
whose restart policy asks for it.

The tag is resolved once: the mission, the replay and a later resume run that image identifier, and refuse if it is
gone. Potklin asks Docker only to inspect an image, run its own container, and remove a container that carries both its
generated name and its label.

Commands run with no network, no Linux capabilities, a read-only system, limits on memory, CPU and processes, and
only the staged copy mounted, without `.env` or `.git`. The image is never pulled for you, and if Docker or the image
is missing the mission refuses to start: it never falls back to your machine. Program names are resolved inside the
image, so write `python`, not a host path. Tools that need the repository history will not work in the sandbox.
`--sandbox-memory`, `--sandbox-cpus` and `--sandbox-readonly` adjust the limits. The container shares the Docker
daemon's kernel: this reduces what a hostile command can reach and is not a proof against every escape.

## Reading the result

The exit code is 0 when the mission is verified, or when it finished and you gave no check; 1 when it did not succeed;
2 on a usage or environment error, including the status `failed`; 130 after Ctrl+C.

| `status` | Meaning |
|---|---|
| `verified` | the model reported completion, every check and holdout passes, at least one check was failing before, the requested review finished, the record of changes is intact, protected files are unchanged, and no command created or changed a file outside the file tools |
| `partially_verified` | the checks pass but one of those conditions does not hold; `verdict.review` and `verdict.integrity` say which |
| `checkpoint_failed` | the record needed for the diff and rollback failed; nothing is claimed |
| `apply_conflict` | isolated mission: the workspace changed meanwhile, so nothing was brought back |
| `checks_passed_non_discriminating` | every check passes, but they already did before the mission, so they prove nothing about it |
| `verification_failed` | the model reported completion and the checks disagree |
| `holdout_failed` | the visible checks pass and a holdout does not: do not trust the change |
| `protected_modified` | a protected file changed; nothing is proven |
| `model_finished_unverified` | no check was given; the answer is only the model's claim |
| `budget_exhausted`, `repeated_action`, `invalid_action` | stopped before success |
| `failed` | environment error, described in `error` |

`outcome` condenses the status into `verified`, `partial`, `unverified`, `blocked` or `failed`. `verdict` keeps the
facts apart: how the run ended, checks, holdout, review and integrity. A test runner that writes reports into the
workspace makes the result partial: send them outside it. `.coverage`, `.pytest_cache` and `__pycache__` are ignored.

**`verified` means your checks pass. It does not mean the change is correct.** A model can satisfy a weak test
without solving the problem, for example by special-casing the tested inputs. Read the `diff` field before you keep
the change, and write checks that are hard to satisfy by accident.

## Review and undo

```sh
potklin diff <mission>
potklin rollback <mission>          # refuses if you edited one of the files since
potklin rollback <mission> --force
potklin log <mission>
```

The mission id is printed on standard error as soon as the mission starts, so an interrupted run can still be undone.
Try without `--force` first; it is needed when a write was cut off half-way, and it overwrites later edits. Whatever
cannot be restored is listed under `unrestored`, its previous content stays in the journal, and the exit code is 1.
`rollback` covers the file tools only: **whatever a command changed is not undone by it.** The mission reports such
files in `untracked_changes`. To be able to undo command effects too, use `--isolate`, and use version control for
anything you cannot afford to lose.

The journal lives in `~/.potklin/journal.sqlite3`. Its event log holds tool names and outcomes, not file content.
Its checkpoint table does hold the previous content of every file a mission changed, until that mission is rolled back.

## Security model

Enforced by the runtime, whatever the model replies:

- file tools stay inside the workspace and refuse links, junctions and Windows device names such as `NUL`;
- `git` is never searched for in the current directory or the workspace;
- `.git`, `.env`, `.env.*` (except `.env.example`), `.vscode`, `.idea` and `.potklin` cannot be read or written, including
  through Windows aliases such as `.git.` or `GIT~1`;
- a tool name that can only mean one permitted tool, such as `commands` for `commands.run`, is accepted; this grants nothing;
- no shell and no model-written command line; a program name that resolves inside the workspace is refused;
- commands do not inherit environment variables whose name suggests a secret;
- a file can only be changed after it was read, and only if it has not changed since;
- the model cannot launch desktop applications from a mission;
- a mission that edits an existing test, or a file a check command names, cannot end `verified` unless you name it
  in `--only` without a wildcard;
- processes a command leaves behind are killed when it ends, its output is cut at 20 MB, and `.netrc`, `.npmrc`,
  `.pypirc`, `.ssh`, `.aws`, `.azure`, `.gnupg`, `.git-credentials` and SSH private keys cannot be read or written;
- files that run by themselves (CI workflows, git and husky hooks, devcontainers, `.gitattributes`, `.envrc`,
  `conftest.py`, `sitecustomize.py`, `.pth`) can be written by the file tools only when you name them in `--only`.

Not enforced. Assume these are possible:

- **Without `--sandbox`, commands are not sandboxed.** The result says so in `isolation`. With `--allow-write` and a command that runs workspace code (any test runner), the model
  can run any code as you: read your files, use the network, change things outside the workspace. The name filter on
  environment variables does not stop code from reading credentials on disk. Run such missions only on projects and
  tasks you would let an unreviewed script run on, or use `--sandbox`.
- **Prompt injection can succeed.** Text in a file can steer the model. Tool results are marked as data, but a local
  model may still obey them; this happened during evaluation. Limit the damage with `--only`, `--protect`,
  `--rollback-on-failure`, and by leaving out `--allow-delete` and `--allow-exec` when the workspace is not yours.
- Path checks are not race-proof against another process changing the workspace during a mission.
- The browser tools give Chromium a dead proxy and perform approved requests themselves, so redirects, WebSockets,
  workers and prefetch cannot reach another origin. This is not an OS network sandbox, and WebRTC is only restricted
  by a Chromium setting that has not been tested here.
- Start the agent with the `potklin` command. From a checkout, `python -P -m potklin` keeps the current directory off
  the module path.
- A browser request that exceeds its time limit is abandoned, but its background thread can linger until the server
  stops sending or the process ends.
- `--only` and `--protect` patterns treat `*` and `?` as wildcards, and `*` also crosses directories.
