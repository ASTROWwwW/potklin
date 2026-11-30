"""Decide where the model's layers go and how large its context is, from what the machine has right now.

Pure functions. A profile is a measurement made on this machine with scripts/placement_ab.py; an estimate is used
only when no measured profile fits, and says so.
"""
import json
from dataclasses import asdict, dataclass
from pathlib import Path

CONTEXTS = (8192, 16384, 24576, 32768, 49152, 65536)
# About three characters per token for code and JSON: erring low would truncate the prompt silently.
CHARS_PER_TOKEN = 3.0
CONTEXT_MARGIN = 768
MB = 1024 * 1024


class ResourceExhausted(RuntimeError):
    """Loading now would push the machine into heavy swapping or fail."""


@dataclass(frozen=True)
class Shape:
    """What the engine reports about the weights."""
    weights_mb: float
    layers: int
    kv_mb_per_1k_tokens: float


def shape_from(show, size_bytes, kv_element_bytes=34 / 32):
    """`show` is Ollama's /api/show answer. The default element size is that of a q8_0 KV cache."""
    info = show.get("model_info") or {}
    arch = info.get("general.architecture")
    layers = info.get(f"{arch}.block_count")
    heads = info.get(f"{arch}.attention.head_count")
    if not arch or not isinstance(layers, int) or layers < 1:
        raise ValueError("the engine does not describe this model's layers")
    embedding = info.get(f"{arch}.embedding_length", 0)
    if isinstance(heads, list):
        heads = max(heads)
    key = info.get(f"{arch}.attention.key_length") or (embedding // heads if heads else 0)
    value = info.get(f"{arch}.attention.value_length") or key
    kv_heads = info.get(f"{arch}.attention.head_count_kv") or heads or 0
    per_layer = sum(kv_heads) / len(kv_heads) if isinstance(kv_heads, list) else kv_heads
    kv = layers * per_layer * (key + value) * kv_element_bytes * 1000 / MB
    return Shape(size_bytes / MB, layers, kv)


def gpu_need_mb(shape, layers, context, fixed_mb):
    """Video memory for `layers` whole layers, their share of the KV cache, and the fixed buffers."""
    share = min(layers, shape.layers) / shape.layers
    return fixed_mb + share * (shape.weights_mb + shape.kv_mb_per_1k_tokens * context / 1000)


def host_need_mb(shape, layers, context):
    return (1 - min(layers, shape.layers) / shape.layers) * (shape.weights_mb + shape.kv_mb_per_1k_tokens * context / 1000)


def layers_that_fit(shape, available_mb, context, fixed_mb):
    fitting = 0
    for layers in range(1, shape.layers + 1):
        if gpu_need_mb(shape, layers, context, fixed_mb) <= available_mb:
            fitting = layers
    return fitting


def context_for(characters, reply_tokens, ceiling, current=0):
    """The smallest context that holds the prompt and the reply. It only grows: a change reloads the model."""
    needed = int(characters / CHARS_PER_TOKEN) + reply_tokens + CONTEXT_MARGIN
    for size in CONTEXTS:
        if size >= needed and size <= ceiling:
            return max(size, current)
    return max(ceiling, current)


@dataclass(frozen=True)
class Profile:
    model_digest: str
    num_gpu: int | None
    context: int
    footprint_mb: float
    decode_tps: float
    measured: str

    @property
    def name(self):
        return "auto" if self.num_gpu is None else f"num_gpu={self.num_gpu}"


def load_profiles(file):
    file = Path(file)
    if not file.is_file():
        return []
    rows = json.loads(file.read_text(encoding="utf-8"))
    return [Profile(**row) for row in rows]


def save_profiles(file, profiles):
    Path(file).parent.mkdir(parents=True, exist_ok=True)
    Path(file).write_text(json.dumps([asdict(p) for p in profiles], indent=1), encoding="utf-8")


@dataclass(frozen=True)
class Choice:
    num_gpu: int | None
    context: int
    expected_tps: float | None
    source: str
    reason: str

    @property
    def name(self):
        return "auto" if self.num_gpu is None else f"num_gpu={self.num_gpu}"


def choose(profiles, shape, digest, free_vram_mb, context, reserve_mb, fixed_mb, avoid=()):
    """The fastest measured profile whose footprint fits what is free, else the most layers estimated to fit.

    The engine's own automatic placement is only ever chosen through a measured profile: under the Windows driver
    model it can count memory other applications hold as free.
    """
    available = free_vram_mb - reserve_mb
    fitting = [p for p in profiles if p.model_digest == digest and p.context >= context and p.footprint_mb <= available
               and ("auto" if p.num_gpu is None else f"num_gpu={p.num_gpu}") not in avoid]
    if fitting:
        best = max(fitting, key=lambda p: (p.decode_tps, -p.footprint_mb))
        return Choice(best.num_gpu, context, best.decode_tps, "measured",
                      f"{best.name} measured at {best.decode_tps} t/s needs {best.footprint_mb:.0f} MiB, "
                      f"{available:.0f} available")
    layers = layers_that_fit(shape, available, context, fixed_mb)
    while layers > 0 and f"num_gpu={layers}" in avoid:
        layers = int(layers * 0.75) if int(layers * 0.75) < layers else layers - 1
    return Choice(layers, context, None, "estimated",
                  f"no measured profile fits {available:.0f} MiB; {layers} of {shape.layers} layers are estimated to fit")


def host_gb(shape, choice):
    layers = shape.layers if choice.num_gpu is None else choice.num_gpu
    return host_need_mb(shape, layers, choice.context) / 1024


def require_room(shape, choice, free_ram_gb, free_commit_gb, current, ram_reserve_gb):
    """Refuse to load into a machine that cannot hold the part of the model left in main memory.

    `current` is the layout this manager has loaded, if any: only what it holds comes back before the new load.
    """
    returned = 0.0 if current is None else host_gb(shape, current)
    new = host_gb(shape, choice)
    # A reload that asks no more of main memory than it gives back adds no pressure. Unloading also returns commit
    # for video memory, so what is free while loaded says nothing about such a reload.
    if current is not None and new <= returned:
        return
    needed = new + ram_reserve_gb - returned
    if free_ram_gb is not None and free_ram_gb < needed:
        raise ResourceExhausted(f"{free_ram_gb} GB of memory free, {needed:.1f} GB needed to load without swapping; "
                                "close applications or use a smaller model")
    # Windows can grow the page file, so only a nearly exhausted commit limit is refused.
    if free_commit_gb is not None and free_commit_gb < 2:
        raise ResourceExhausted(f"only {free_commit_gb} GB of commit memory left; loading now would stall the machine")


class Watch:
    """Flags a collapse of decode speed: several consecutive replies far below what was expected."""

    def __init__(self, expected=None, floor=0.4, needed=2, minimum_tokens=24):
        self.expected, self.floor, self.needed, self.minimum_tokens = expected, floor, needed, minimum_tokens
        self.best, self.low = 0.0, 0

    def observe(self, tokens, seconds):
        """Return (tokens per second or None, collapsed). Short replies say too little to judge."""
        if not tokens or not seconds or tokens < self.minimum_tokens:
            return None, False
        speed = tokens / seconds
        reference = self.expected or self.best
        self.low = self.low + 1 if reference and speed < self.floor * reference else 0
        self.best = max(self.best, speed)
        return speed, self.low >= self.needed
