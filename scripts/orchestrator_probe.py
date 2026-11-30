"""Live planning and verifier-driven escalation on synthetic read-only data."""
import argparse
import json
import tempfile
from pathlib import Path
from potklin.core import Journal
from potklin.mission import MissionRunner
from potklin.mods import Workspace, build_registry
from potklin.ollama import Ollama
from potklin.orchestrator import Contract, Orchestrator, RunStore

RECORDS = {"record.txt": "PK829471", "second.txt": "PK593248"}


def proven(result):
    """Each reference must be in the final answer, and its file must really have been read."""
    seen = {o.get("args", {}).get("path") for h in result["history"] for o in h["observations"] if o.get("verified")}
    return all(marker in (result["answer"] or "") and path in seen for path, marker in RECORDS.items())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    args = parser.parse_args()
    failures = 0
    for mode in ("auto", "deep"):
        with tempfile.TemporaryDirectory() as tmp:
            for path, marker in RECORDS.items():
                Path(tmp, path).write_text("reference " + marker, encoding="utf-8")
            journal = Journal(":memory:")
            try:
                runner = MissionRunner(build_registry(tmp), journal, Ollama(args.model, context=16384, timeout=600),
                                       Workspace(tmp))
                orchestrator = Orchestrator(runner, RunStore(journal.db), verifier=proven)
                result = orchestrator.start(Contract("Read record.txt and second.txt and report both exact references.",
                                                     ["filesystem"], mode))
            finally:
                journal.close()
        failures += not result["verified"]
        print(json.dumps({"suite": "orchestrator", "mode": mode, "status": result["status"],
                          "steps": result["steps_used"], "tasks": result["tasks"],
                          "attempts": result["attempts"]}, ensure_ascii=False), flush=True)
    return int(bool(failures))


if __name__ == "__main__":
    raise SystemExit(main())
