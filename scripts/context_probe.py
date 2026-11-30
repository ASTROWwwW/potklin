"""How much prompt a long mission sends, and how much of it an engine's prefix cache could not reuse.

Deterministic and model free: a scripted agent reads, edits and rereads files. It runs against whichever `potklin`
is importable, so the same script measures an older revision with PYTHONPATH. Characters are a proxy for tokens,
and a shared prefix is only what a cache could reuse: neither is a latency measurement.
"""
import argparse
import json
import os
import tempfile
from pathlib import Path
from potklin.core import Journal
from potklin.mission import MissionRunner
from potklin.mods import Workspace, build_registry


class Reader:
    def __init__(self, steps, files):
        self.steps, self.files, self.number = steps, files, 0
        self.previous, self.sent, self.fresh, self.largest = "", 0, 0, 0

    def chat(self, messages, tools=None, **options):
        text = json.dumps(tools or []) + "".join(json.dumps(m, ensure_ascii=False) for m in messages)
        self.sent += len(text)
        self.fresh += len(text) - len(os.path.commonprefix((self.previous, text)))
        self.previous, self.largest = text, max(self.largest, len(text))
        self.number += 1
        if self.number > self.steps:
            return {"message": {"content": "done"}}
        index = (self.number * 7) % self.files
        # Distinct windows, so no call is refused as a repeat.
        call = {"name": "files.read_lines", "arguments": {"path": f"module{index}.py", "start": str(self.number),
                                                          "count": "60"}}
        return {"message": {"content": f"Looking at module{index}.", "tool_calls": [{"function": call}]}}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--steps", nargs="+", type=int, default=[8, 20, 45])
    parser.add_argument("--budgets", nargs="+", type=int, default=[24000, 36000])
    parser.add_argument("--label", default="current")
    args = parser.parse_args()
    for budget in args.budgets:
        for steps in args.steps:
            with tempfile.TemporaryDirectory() as tmp:
                for index in range(12):
                    body = "".join(f"def value_{index}_{n}():\n    return {n}\n" for n in range(200))
                    Path(tmp, f"module{index}.py").write_text(body, encoding="utf-8")
                journal, model = Journal(":memory:"), Reader(steps, 12)
                try:
                    runner = MissionRunner(build_registry(tmp), journal, model, Workspace(tmp), context_budget=budget)
                    result = runner.run("study the modules", {"filesystem"}, steps + 1)
                finally:
                    journal.close()
            print(json.dumps({"engine": args.label, "budget": budget, "steps": steps, "status": result["status"],
                              "calls": model.number, "sent_chars": model.sent, "not_reusable_chars": model.fresh,
                              "largest_prompt_chars": model.largest}), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
