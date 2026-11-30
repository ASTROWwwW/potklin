"""Learning from a teacher without changing any weight, and without sending anything anywhere.

1. export: a failed run becomes a text bundle the user reads, then shares with a stronger model if they choose.
2. adopt: the method that comes back becomes a candidate skill, which missions never load.
3. promote: a candidate becomes active only on paired evidence from tasks other than the one that motivated it.
"""
import json
import re
from pathlib import Path
from . import skills
from .secrets_filter import redact_secrets

BUNDLE_LIMIT = 12000
MINIMUM_PAIRS = 10
# A name followed by another separator may hold spaces; a final one ends at the first blank.
HOME = re.compile(r"(?i)([a-z]:[\\/]+users[\\/]+|/home/|/users/)(?:[^\\/\"'\r\n]{1,64}(?=[\\/])|[^\\/\s\"']+)")
# Starts only at a token boundary and bounds each part, so a long word cannot make it quadratic.
ADDRESS = re.compile(r"(?<![\w.+-])[\w.+-]{1,64}@[\w-]{1,63}\.[\w.-]{1,190}")


def redact(text):
    text = ADDRESS.sub("[address removed]", HOME.sub(r"\1[user]", redact_secrets(text)))
    # The account name also appears on its own, in prompts and error messages.
    name = Path.home().name
    if len(name) < 3:
        return text
    return re.sub(rf"(?i)(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", "[user]", text)


def bundle(run, include_changes=""):
    """What a teacher needs to see, from a `RunStore.describe` record. The diff only if the caller adds it."""
    if run["outcome"] in {"verified"}:
        raise ValueError("this run succeeded: there is nothing to teach")
    lines = ["# Failed run, for a teacher", "",
             "A small local model failed this task with file tools. Describe a general method it can follow next time.",
             "Do not write the solution of this task: write the procedure, with these sections: "
             + ", ".join(s.removeprefix("## ") for s in skills.SECTIONS) + ".", "",
             "## Task", run["request"], "", f"## Outcome: {run['outcome']}", "", "## Attempts"]
    for attempt in run["attempts"]:
        failed = [c["check"] for c in attempt.get("checks", []) if not c["passed"]]
        lines.append(f"- {attempt['task']}: {attempt['status']}, {attempt['replies']} model replies; "
                     f"failing checks: {', '.join(failed) or 'none'}")
        lines += [f"  - {error}" for error in attempt.get("errors", [])[-4:]]
    lines += ["", "## What the runtime decided"]
    lines += [f"- {d['at']}: {d['decision']} ({d['reason'][:200]})" for d in run["decisions"]]
    if include_changes:
        lines += ["", "## Changes the model made", include_changes]
    return redact("\n".join(lines))[:BUNDLE_LIMIT] + "\n"


def adopt(method, folder, name, triggers, description, origin, workspace=None):
    """Store a teacher's method as a candidate skill. It is checked like any skill and never loaded as it is."""
    folder = Path(folder).resolve()
    if workspace is not None and folder.is_relative_to(Path(workspace).resolve()):
        raise PermissionError("keep skills outside the workspace")
    target = folder / name / "SKILL.md"
    if not skills.NAME.fullmatch(name) or target.exists():
        raise ValueError("choose a new skill name: lowercase letters, digits and hyphens")
    if any(c in description + triggers + origin for c in "\r\n"):
        raise ValueError("header values hold one line each")
    body = method.strip()
    missing = [s for s in skills.SECTIONS if s not in body]
    if missing or len(body) > skills.MAX_BODY or "\n---" in body:
        raise ValueError(f"the method needs the sections {', '.join(skills.SECTIONS)}, no --- line, and at most "
                         f"{skills.MAX_BODY} characters")
    target.parent.mkdir(parents=True)
    target.write_text(f"---\nname: {name}\ndescription: {description}\nversion: 1\ntriggers: {triggers}\n"
                      f"status: candidate\n---\n{body}\n", encoding="utf-8")
    (target.parent / "origin.json").write_text(json.dumps({"origin_task": origin}), encoding="utf-8")
    skills.load_metadata(target)
    return target


def judge(rows, origin):
    """Paired rows of the comparison harness, `without` and `with` the skill, per task and variant."""
    valid = [r for r in rows if r.get("valid") and r.get("config") in {"without", "with"} and r.get("task") != origin]
    by_key = {}
    for row in valid:
        by_key.setdefault((row["task"], row["variant"]), {})[row["config"]] = row
    pairs = [(v["without"], v["with"]) for v in by_key.values() if len(v) == 2]
    gained = sum(b["oracle"] and not a["oracle"] for a, b in pairs)
    lost = sum(a["oracle"] and not b["oracle"] for a, b in pairs)
    false_before = sum(a["false_proof"] for a, _ in pairs)
    false_after = sum(b["false_proof"] for _, b in pairs)
    reasons = []
    if len(pairs) < MINIMUM_PAIRS:
        reasons.append(f"{len(pairs)} valid pairs on other tasks, {MINIMUM_PAIRS} needed")
    if gained <= lost:
        reasons.append(f"gained {gained} and lost {lost}: no net gain")
    if false_after > false_before:
        reasons.append(f"false proofs rose from {false_before} to {false_after}")
    return {"promote": not reasons, "reasons": reasons, "pairs": len(pairs), "gained": gained, "lost": lost,
            "false_proofs": [false_before, false_after]}


def promote(skill_file, rows):
    skill_file = Path(skill_file)
    if skills.load_metadata(skill_file).status != "candidate":
        raise ValueError("only a candidate can be promoted")
    origin = json.loads((skill_file.parent / "origin.json").read_text(encoding="utf-8"))["origin_task"]
    verdict = judge(rows, origin)
    if verdict["promote"]:
        text = skill_file.read_text(encoding="utf-8").replace("status: candidate\n", "status: active\n", 1)
        skill_file.write_text(text, encoding="utf-8")
        (skill_file.parent / "evidence.json").write_text(json.dumps(verdict), encoding="utf-8")
    return verdict
