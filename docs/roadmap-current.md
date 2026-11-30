# Current roadmap

Progress and evidence live in the [task list](tasklist.md). Order of the remaining work:

1. Measure `standard` against 1.0.0rc2 and `auto` on the same Ollama session, on an idle machine. Make `auto` the
   default only if it raises verified success without more false proofs.
2. Context: structured working memory and an incremental project index.
3. Inference: a backend interface, then Ollama against llama.cpp with identical weights, sampling and cold or warm
   conditions; keep whatever gives the shorter time to a verified result.
4. Skills and persistent memory inside missions, kept only where an evaluation on unseen tasks shows a gain.
5. Teacher and student learning without changing weights.
6. Browser, documents, Git and desktop as tools of the same orchestrator.
7. A campaign of varied, independent scenarios with matched baselines.

No general-agent or GPT-5 parity is claimed. An improvement counts when it shortens the time to a correct, verified
result or raises success at the same budget without unacceptable regressions.
