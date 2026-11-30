"""Where a mission's time and tokens go. Numbers and names only: no prompt or file content is kept."""
import json
import os

OLLAMA_NANOSECONDS = {"load_duration": "load_s", "prompt_eval_duration": "prompt_s", "eval_duration": "output_s",
                      "total_duration": "engine_s"}
OLLAMA_COUNTS = {"prompt_eval_count": "prompt_tokens", "eval_count": "output_tokens"}
SUMMED = ("wall_s", "load_s", "prompt_s", "output_s", "prompt_tokens", "output_tokens", "prompt_chars", "reused_chars")


class Metrics:
    def __init__(self, sample=None):
        self.sample = sample
        self.calls = []
        self.tools = []
        self.verifications = []
        self.previous = ""

    def model_call(self, kind, messages, tools, seconds, reply=None, error=None):
        sent = json.dumps(tools or [], ensure_ascii=False) + "".join(json.dumps(m, ensure_ascii=False) for m in messages)
        # The part shared with the previous request is what an engine's prompt cache can skip reading again.
        entry = {"kind": kind, "wall_s": round(seconds, 3), "messages": len(messages), "prompt_chars": len(sent),
                 "reused_chars": len(os.path.commonprefix((self.previous, sent)))}
        self.previous = sent
        reply = reply or {}
        for source, name in OLLAMA_NANOSECONDS.items():
            if isinstance(reply.get(source), int):
                entry[name] = round(reply[source] / 1e9, 3)
        for source, name in OLLAMA_COUNTS.items():
            if isinstance(reply.get(source), int):
                entry[name] = reply[source]
        client = reply.get("client") or getattr(error, "partial", None) or {}
        entry.update({k: client[k] for k in ("first_output_s", "chunks", "phase") if client.get(k) is not None})
        if reply.get("done_reason"):
            entry["done_reason"] = reply["done_reason"]
        if error is not None:
            entry["error"] = type(error).__name__
        if self.sample is not None:
            entry["resources"] = self.sample()
        self.calls.append(entry)
        return entry

    def tool(self, name, seconds):
        self.tools.append((name, seconds))

    def verification(self, seconds):
        self.verifications.append(seconds)

    def mark(self):
        return len(self.calls), len(self.tools), len(self.verifications)

    def summary(self, since=(0, 0, 0)):
        calls = self.calls[since[0]:]
        kinds = {}
        for call in calls:
            total = kinds.setdefault(call["kind"], {"calls": 0})
            total["calls"] += 1
            for key in SUMMED:
                if key in call:
                    total[key] = round(total.get(key, 0) + call[key], 3)
        tools = {}
        for name, seconds in self.tools[since[1]:]:
            tools[name] = round(tools.get(name, 0) + seconds, 3)
        readings = [c["resources"] for c in calls if "resources" in c]

        def extreme(key, pick):
            values = [r[key] for r in readings if r.get(key) is not None]
            return pick(values) if values else None

        return {"model_calls": len(calls), "by_kind": kinds, "tool_seconds": tools,
                "verification_seconds": round(sum(self.verifications[since[2]:]), 3),
                "lowest_ram_free_gb": extreme("ram_free_gb", min),
                "lowest_commit_free_gb": extreme("commit_free_gb", min),
                "highest_vram_used_mb": extreme("vram_used_mb", max), "calls": calls[-200:]}
