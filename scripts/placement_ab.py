"""Decode speed under different placements of the same weights, interleaved so that drift hits all of them.

Protocol, per round and per placement: unload; a first call loads the model and is discarded; a second call is
timed with nothing else running; a third call runs while the Windows probe samples GPU memory, PCIe and paging,
and its timing is not used. Prompt, sampling, context and thread count are those of scripts/inference_matrix.py.
"""
import argparse
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from statistics import median
from potklin import placement, resources
from potklin.ollama import Ollama
from potklin.watchdog import ResourceSuspend
from scripts.bench_watch import STOPPED, watching

PROMPT = "Write a technical explanation of why regression tests matter. Use at least 300 words, no code."
PROBE = Path(__file__).with_name("windows_gpu_probe.ps1")


def label(layers):
    return "auto" if layers is None else f"num_gpu={layers}"


def parse_placements(values):
    return [None if v == "auto" else int(v) for v in values]


def call(client, tokens, tag):
    # A different first line each time, so no call is answered from the prompt cache of the previous one.
    reply = client.chat([{"role": "user", "content": f"[{tag}] {PROMPT}"}], tokens=tokens)
    seconds = reply.get("eval_duration", 0) / 1e9
    return {"output_tokens": reply.get("eval_count"), "decode_tps": round(reply.get("eval_count", 0) / seconds, 2)
            if seconds else None, "prompt_tokens": reply.get("prompt_eval_count"),
            "prompt_s": round(reply.get("prompt_eval_duration", 0) / 1e9, 2),
            "load_s": round(reply.get("load_duration", 0) / 1e9, 2),
            "first_output_s": reply["client"]["first_output_s"], "wall_s": reply["client"]["wall_s"]}


def probe(samples):
    run = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PROBE), "-Samples",
                          str(samples), "-EverySeconds", "3"], capture_output=True, text=True, encoding="utf-8",
                         errors="replace", timeout=600)
    return [json.loads(line) for line in run.stdout.splitlines() if line.startswith("{")]


def probed_call(client, tokens, tag):
    found = []
    watcher = threading.Thread(target=lambda: (time.sleep(4), found.extend(probe(3))))
    watcher.start()
    timing = call(client, tokens, tag)
    watcher.join()
    return timing, found


def figures(samples):
    """Medians over the probe samples taken while the model was generating."""
    keys = ("vram_used_mb", "power_w", "gpu_util_pct", "mem_ctrl_util_pct", "pcie_rx_mb_s", "pcie_tx_mb_s",
            "adapter_shared_mb", "committed_gb", "commit_limit_gb", "pages_input_s", "disk_read_mb_s")
    out = {}
    for key in keys:
        values = [float(s[key]) for s in samples if s.get(key) is not None]
        if values:
            out[key] = round(median(values), 1)
    mine = [p for s in samples for p in s.get("gpu_memory_by_process", []) if p["name"] == "llama-server"]
    if mine:
        out["llama_dedicated_mb"] = median(p["dedicated_mb"] for p in mine)
        out["llama_shared_mb"] = median(p["shared_mb"] for p in mine)
    return out


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", required=True)
    parser.add_argument("--placements", nargs="+", default=["auto", "16", "8"])
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--context", type=int, default=24576)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--tokens", type=int, default=128)
    parser.add_argument("--out", required=True)
    parser.add_argument("--save-profiles", help="write the median of each placement as a profile --adaptive can use")
    args = parser.parse_args()
    placements = parse_placements(args.placements)
    digest = {m["name"]: m.get("digest") for m in Ollama(args.model, timeout=30).request("/api/tags")["models"]}
    rows, stopped, client = [], None, None
    with open(args.out, "a", encoding="utf-8") as out, watching() as watch:
        try:
            watch.admit()
        except ResourceSuspend as error:
            print(json.dumps({"stopped": str(error)}))
            return STOPPED
        header = {"manifest": True, "model": args.model, "digest": digest.get(args.model), "context": args.context,
                  "threads": args.threads, "tokens": args.tokens, "placements": [label(p) for p in placements],
                  "machine": resources.sample(cpu_seconds=2), "time": time.time()}
        print(json.dumps(header), file=out, flush=True)
        for round_number in range(args.rounds):
            for layers in placements:
                client = Ollama(args.model, context=args.context, threads=args.threads, timeout=900,
                                options={} if layers is None else {"num_gpu": layers})
                client.unload()
                try:
                    watch.between()
                except ResourceSuspend as error:
                    stopped = str(error)
                    break
                watch.guard(client)
                before = resources.sample(cpu_seconds=2)
                row = {"placement": label(layers), "round": round_number, "before": before}
                try:
                    row["load"] = call(client, 8, f"load {round_number} {layers}")
                    row["timed"] = call(client, args.tokens, f"timed {round_number} {layers}")
                    row["probed"], samples = probed_call(client, args.tokens, f"probe {round_number} {layers}")
                    row["during"] = figures(samples)
                except ResourceSuspend as error:
                    stopped = str(error)
                    break
                except (RuntimeError, ValueError, OSError) as error:
                    row["error"] = f"{type(error).__name__}: {error}"[:300]
                rows.append(row)
                print(json.dumps(row), file=out, flush=True)
                print(json.dumps({"placement": row["placement"], "round": round_number,
                                  "decode_tps": row.get("timed", {}).get("decode_tps"),
                                  "load_s": row.get("load", {}).get("load_s"), "during": row.get("during"),
                                  "error": row.get("error")}), flush=True)
            if stopped:
                break
        if client is not None:
            client.unload()
    if stopped:
        # A partial campaign saves no profile: its medians would rest on fewer rounds than asked.
        print(json.dumps({"stopped": stopped}))
        return STOPPED
    summary = {label(p): [r["timed"]["decode_tps"] for r in rows if r["placement"] == label(p) and "timed" in r]
               for p in placements}
    if args.save_profiles:
        profiles = placement.load_profiles(args.save_profiles)
        for layers in placements:
            own = [r for r in rows if r["placement"] == label(layers) and "timed" in r
                   and r.get("during", {}).get("llama_dedicated_mb")]
            if own:
                kept = [p for p in profiles if (p.model_digest, p.num_gpu, p.context)
                        != (digest.get(args.model), layers, args.context)]
                profiles = kept + [placement.Profile(
                    digest.get(args.model), layers, args.context,
                    median(r["during"]["llama_dedicated_mb"] for r in own),
                    median(r["timed"]["decode_tps"] for r in own), time.strftime("%Y-%m-%d"))]
        placement.save_profiles(args.save_profiles, profiles)
    print(json.dumps({"summary": "placement_ab", "decode_tps": summary,
                      "median": {k: median(v) if v else None for k, v in summary.items()}}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
