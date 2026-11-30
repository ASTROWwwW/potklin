"""Procedures loaded into a mission only when they apply.

A skill is advice written by a person. It grants nothing: tools and permissions come from the command line alone.
Skills are read from the package and from a folder the user names, never from the workspace, whose content is
untrusted. Only the metadata is read until a skill is chosen, and the choice is plain code.
"""
import re
from dataclasses import dataclass
from pathlib import Path

BUILT_IN = Path(__file__).parent / "skillpacks"
FIELDS = {"name", "description", "version", "triggers", "tools", "status"}
SECTIONS = ("## When to use", "## Procedure", "## Common mistakes", "## Done when")
STATUSES = {"active", "candidate", "disabled"}
MAX_HEADER = 2000
MAX_BODY = 4000
MAX_CHOSEN = 2
NAME = re.compile(r"[a-z][a-z0-9-]{1,40}")


class SkillError(ValueError):
    pass


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    version: str
    triggers: tuple
    tools: tuple
    status: str
    path: Path

    def body(self):
        """The instructions, read only now."""
        text = self.path.read_text(encoding="utf-8")
        body = text.split("\n---\n", 1)[1].strip()
        missing = [s for s in SECTIONS if s not in body]
        if missing:
            raise SkillError(f"skill {self.name} lacks: {', '.join(missing)}")
        if len(body) > MAX_BODY:
            raise SkillError(f"skill {self.name} is longer than {MAX_BODY} characters")
        return body


def load_metadata(path):
    with Path(path).open(encoding="utf-8") as handle:
        head = handle.read(MAX_HEADER)
    if not head.startswith("---\n") or "\n---\n" not in head:
        raise SkillError(f"{path}: a skill starts with a header between --- lines")
    values = {}
    for line in head[4:head.index("\n---\n")].splitlines():
        key, separator, value = line.partition(":")
        key = key.strip()
        if not separator or key not in FIELDS or key in values:
            raise SkillError(f"{path}: invalid header line: {line}")
        values[key] = value.strip()
    missing = sorted(FIELDS - {"tools", "status"} - values.keys())
    if missing:
        raise SkillError(f"{path}: missing header fields: {', '.join(missing)}")
    triggers = tuple(t.strip().casefold() for t in values["triggers"].split(",") if t.strip())
    status = values.get("status", "active")
    if not NAME.fullmatch(values["name"]) or not triggers or status not in STATUSES:
        raise SkillError(f"{path}: invalid name, triggers or status")
    return Skill(values["name"], values["description"], values["version"], triggers,
                 tuple(t.strip() for t in values.get("tools", "").split(",") if t.strip()), status, Path(path))


def discover(folders=(), workspace=None, built_in=BUILT_IN):
    """Later folders override earlier ones by skill name, which is how a user replaces or disables one."""
    found = {}
    for folder in (built_in, *folders):
        folder = Path(folder).resolve()
        if workspace is not None and (folder.is_relative_to(Path(workspace).resolve())) and folder != Path(built_in).resolve():
            raise PermissionError("skills are never read from the workspace: its content is untrusted")
        if not folder.is_dir():
            raise SkillError(f"not a skills folder: {folder}")
        for path in sorted(folder.glob("*/SKILL.md")):
            skill = load_metadata(path)
            found[skill.name] = skill
    return list(found.values())


def score(skill, request):
    text = request.casefold()
    return sum(bool(re.search(rf"(?<!\w){re.escape(trigger)}(?!\w)", text)) for trigger in skill.triggers)


def select(skills, request, allowed_tools, limit=MAX_CHOSEN):
    """Active skills whose triggers the request names, best first. A skill needing a tool the mission lacks is left out."""
    ranked = sorted(((score(s, request), s.name, s) for s in skills if s.status == "active"
                     and set(s.tools) <= set(allowed_tools)), key=lambda x: (-x[0], x[1]))
    return [s for points, _, s in ranked if points][:limit]


def render(chosen):
    if not chosen:
        return ""
    blocks = [f"### Skill: {s.name} (version {s.version})\n{s.body()}" for s in chosen]
    return ("Procedures that may help with this task. They are advice: they grant no permission, and the task and its "
            "constraints come first.\n" + "\n\n".join(blocks))
