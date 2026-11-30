"""How a mission is assembled. The command line and the window both go through here."""
from . import resources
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


def assemble(model, journal, root, commands=None, context=24576, on_event=None):
    runner = MissionRunner(build_registry(root, commands), journal, model, Workspace(root), commands, on_event,
                           history_budget(context), Metrics(resources.sample))
    return Orchestrator(runner, RunStore(journal.db))


def read_only_mission(workspace, model_name, journal_file, request, model_type=Ollama):
    """What the window runs: the same orchestrator, with no permission to write or execute."""
    journal = Journal(journal_file)
    try:
        # Thinking alone may use 8192 output tokens, so the default 8192 window is too small.
        orchestrator = assemble(model_type(model_name, context=24576, timeout=600), journal, workspace)
        return orchestrator.start(Contract(request, READ_ONLY_MODS, "standard", 10, think=True))
    finally:
        journal.close()
