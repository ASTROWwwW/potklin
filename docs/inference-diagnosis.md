# Why the 35B model ran at 4 tokens/s, 2026-11-30

Reference machine: RTX 5080 16 GiB, Core Ultra 9 285K, 64 GiB DDR5, Windows 11, Ollama 0.40.18. Model
`huihui_ai/Qwen3.6-abliterated:35b-a3b`, digest `7054366dd0af…`. Server settings: flash attention, `q8_0` KV cache,
one parallel request. The desktop was in use during every measurement; no application was closed and no system
setting changed. **An idle-machine measurement has not been made.**

## Which baseline

`docs/benchmarks-2026-11-25.md` reports 86 to 92 t/s. That was an 8K context with short outputs, from scripts that
were not published, so it cannot be reproduced exactly. The comparable figure comes from the Ollama server logs of
the agent campaign of 2026-11-28, same weights: **median 30.6 t/s over 292 replies** (11.3 to 46.3). Two sessions of
2026-11-26 logged medians of 59 and 60 t/s on a handful of replies. In those loads the engine placed all layers on
the GPU with 19 or 25 layers of expert weights in main memory and reported about 2 GiB left free.

## Placement comparison

`scripts/placement_ab.py`: context 24576, 8 threads, temperature 0, seed 42, 128 output tokens, the prompt of
`inference_matrix.py`. Per cell: unload, one discarded loading call, one timed call with nothing else running, one
call sampled by `scripts/windows_gpu_probe.ps1` and not timed. Two campaigns, placements interleaved.

| Placement | Timed runs, t/s | Median | `llama-server` dedicated | PCIe sent while generating | Total VRAM used |
|---|---|---|---|---|---|
| automatic | 4.86, 4.69 | **4.8** | 12.5 GiB | 8.6 to 8.9 GB/s | 15.5 GiB |
| `num_gpu=8` | 21.69 | 21.7 | 4.3 GiB | 0.06 GB/s | 7.6 GiB |
| `num_gpu=16` | 28.72, 28.05, 29.63 | **28.7** | 8.5 GiB | 0.05 to 0.07 GB/s | 11.7 to 12.0 GiB |
| `num_gpu=20` | 33.18, 33.54 | **33.4** | 10.6 GiB | 0.05 GB/s | 14.0 GiB |
| `num_gpu=24` | 31.94, 31.57 | 31.8 | 12.5 GiB | 0.05 GB/s, one run at 4.0 | 15.5 GiB |

## Cause

At each of the six loads in the first campaign's server log, CUDA reported **exactly 14985 MiB free**, while
`nvidia-smi` read about 12600 MiB free between loads: other applications held about 3.4 GiB. The automatic
placement believes the CUDA figure, takes 12.8 GiB for layers, and the vision projector (about 1.27 GiB, loaded
even for text) and compute buffers come on top. The total exceeds the card, and Windows keeps the process running
by moving memory over PCIe.

Observed with the automatic placement, and gone with a placement that fits:

- sustained PCIe traffic in both directions, 7 to 14 GB/s;
- the GPU reported 95 to 98 % busy while drawing about 100 W (the lab recorded up to 361 W) with its memory
  controller near 12 %;
- decode speed 6 to 7 times lower.

Ruled out as the cause: SSD paging (disk reads near zero, few pages read back during the automatic runs), clocks
(2865 MHz core), temperature (44 °C), PCIe link (generation 5, 16 lanes).

"Shared GPU memory" is **not** a sign of trouble by itself: it also counts the host buffers holding the layers left
on the CPU (13.9 GiB at 28.7 t/s). Sustained two-way PCIe traffic is the sign.

Under the Windows driver model, CUDA allocations can overflow into system memory instead of failing. The NVIDIA
setting "CUDA - Sysmem Fallback Policy" controls this. The sources found were mostly secondary (blogs and forum
posts), such as [an NVIDIA forum thread](https://forums.developer.nvidia.com/t/cudamalloc-with-sysmem-fallback/347791)
and [a vendor note](https://docs.cognex.com/deep-learning_400/web/EN/deep-learning/Content/Topics/optimization/gpu-disable-shared.htm).
It was neither changed nor tested here.

## What Potklin does about it

`--adaptive` reads the memory free now with `nvidia-smi`, keeps a reserve (`--vram-reserve-mb`, default 1024), and
picks the fastest measured profile whose footprint fits. Without a fitting profile it estimates how many layers fit.
It never assumes the automatic placement. Between requests it reconfigures after two replies far below the expected
speed, after a silent reply or after an engine crash, with bounded retries, and it refuses to load when main memory
could not hold the rest of the model. These reactions are tested with a simulated engine; none was triggered on the
real one.

Profiles for this machine come from the two campaigns above:

```sh
python -m scripts.placement_ab --model <tag> --placements 16 20 24 --rounds 2 --out ab.jsonl --save-profiles ~/.potklin/profiles.json
```

## One end-to-end check

The same sandboxed mission on the same busy machine:

| | automatic placement | `--adaptive` |
|---|---|---|
| Outcome | `failed`, reply timeout after 681 s | `verified` and applied after 150 s |
| Decode speed on long replies | about 3.5 t/s | about 27 t/s |
| Choice | none | `num_gpu=20` from its measured profile, 11830 MiB available |

One mission each, not interleaved: the placement table is the controlled comparison, this shows the mechanism working
on the real engine. 43 of the 150 s were two model loads, 22 s of them caused by growing the context from 8K to 16K;
the manager now starts at 16K, re-measured below. Lowest free commit memory was 2.2 GiB.

**The `verified` result was wrong.** A hidden oracle found that the delivered function accepts `-1s`, which its
docstring forbids. The visible test passed and the review pass missed it. Faster inference does not make a proof
stronger; only holdouts and better checks do.

## Starting at 16K, re-measured

Same protocol as the placement table, context 16384, `num_gpu=20`, two rounds: 27.24 and 31.05 t/s (loads 19 and
35 s). At 24576 earlier the same evening: 33.18 and 33.54. The two campaigns were not interleaved with each other, so
the difference is not attributed to the context size, and the 24576 profile's speed is not a promise at 16384.

The same mission with the manager starting at 16K loaded the model **once** (21.6 s) instead of twice (43.3 s). It
took 170.7 s against 150 s: the model took another path, with replies of 1004 and 1336 tokens, so the two wall times
do not compare. **Free commit memory fell to 0.1 GiB** during this run while Windows was growing the page file. The
manager only checks commit memory before a load; running that close to the limit remains a risk.

The result was `verified` again and **wrong in the same way**: a different implementation that also accepts `-1s`.
Two runs out of two, with the visible test passing and the review pass on.

## Still open

- **Two engine crashes.** In the second round of the first campaign, loading `num_gpu=16` then `num_gpu=8` right
  after an automatic load ended with `CUDA error: shared object initialization failed` and exit code `0xc0000409`.
  Commit memory was within about 1 GiB of its limit during that period. The second campaign, with commit memory just
  as high, had no crash, so the cause is not established.
- **Commit memory.** Loading the model commits about 25 GiB; Windows grew the page file from a 75.8 GiB to a 95.8 GiB
  limit during the session, with free commit as low as 0.8 GiB. Its effect on speed was not isolated.
- The vision projector's video memory could hold more layers for text work. Ollama offers no per-request switch.
- Prefill speed, quality equivalence between placements (same weights and sampling, not compared output by output),
  thread counts, other context sizes, llama.cpp directly, Intel accelerators.

## Moving light graphics to the Intel GPU

Not tested: it changes per-application graphics settings, which needs the owner's authorisation. With the model
unloaded, `nvidia-smi` showed about 3.3 to 3.5 GiB in use. The processes with the largest allocations were Roblox
Studio, the desktop window manager, Discord and Wallpaper Engine. Windows' per-process counters add up to more than
the card reports as used, so they show candidates, not what moving each would free. From the placement table, each
extra GPU layer takes about 0.5 GiB.
