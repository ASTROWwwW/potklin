"""How a mission is assembled. The command line and the window both go through here."""
import os
from pathlib import Path
from . import memory as notebook
from . import placement, resources, skills
from .governor import Governor
from .core import Journal
from .metrics import Metrics
from .mission import MissionRunner
from .mods import Workspace, build_registry
from .ollama import Ollama
from .orchestrator import Contract, Orchestrator, RunStore

READ_ONLY_MODS = ["coding", "cyber", "documents", "filesystem"]


def history_budget(context):
    """About two characters of history per token, once the reply and the tool schemas are reserved."""
    return max(4000, min(128000, (context - 6000) * 2))


def assemble(model, journal, root, commands=None, context=24576, on_event=None, watchdog=None):
    if watchdog is not None:
        # The same watch drops a reply, kills a command and gates the next request.
        client = getattr(model, "client", model)
        if hasattr(client, "abort"):
            client.abort = watchdog.critical
        if commands is not None:
            commands.abort = watchdog.critical
    runner = MissionRunner(build_registry(root, commands), journal, model, Workspace(root), commands, on_event,
                           history_budget(context), Metrics(resources.sample), watchdog)
    return Orchestrator(runner, RunStore(journal.db))


def profiles_file(journal_file):
    return Path(journal_file).resolve().parent / "profiles.json"


def governed(client, profiles_path, reserve_mb, on_event=None):
    """Wrap a client so placement and context follow the machine. Measured profiles come from placement_ab."""
    if not 0 <= reserve_mb <= 16384:
        raise ValueError("--vram-reserve-mb must be within 0..16384")
    return Governor(client, placement.load_profiles(profiles_path), reserve_mb, on_event=on_event)


def project_scope(workspace):
    return os.path.normcase(str(Path(workspace).resolve()))


def guidance(journal, workspace, request, mods, skill_folders=None, recall=False):
    """Advice added to a mission, and the record of what was added. `skill_folders` None leaves skills off."""
    parts, used = [], {"skills": [], "memory": []}
    if skill_folders is not None:
        tools = build_registry(workspace).select(set(mods))
        chosen = skills.select(skills.discover(skill_folders, workspace), request, tools)
        parts.append(skills.render(chosen))
        used["skills"] = [{"name": s.name, "version": s.version} for s in chosen]
    if recall:
        notes = notebook.Memory(journal.db).recall(request, project_scope(workspace))
        parts.append(notebook.render(notes))
        used["memory"] = [n["id"] for n in notes]
    return "\n\n".join(filter(None, parts)), used


def read_only_mission(workspace, model_name, journal_file, request, model_type=Ollama):
    """What the window runs: the same orchestrator, with no permission to write or execute."""
    journal = Journal(journal_file)
    try:
        # Thinking alone may use 8192 output tokens, so the default 8192 window is too small.
        orchestrator = assemble(model_type(model_name, context=24576, timeout=600), journal, workspace)
        return orchestrator.start(Contract(request, READ_ONLY_MODS, "standard", 10, think=True))
    finally:
        journal.close()
