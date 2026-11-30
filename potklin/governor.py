"""A model client that adapts placement and context to the machine, between requests.

A request may be cancelled and sent again after a reconfiguration: nothing runs on a reply until it is complete,
so sending it twice has no side effect.
"""
import json
import time
from . import placement, resources
from .ollama import ModelTimeout

# Compute buffers, driver context and the vision projector this model loads, on top of layers and KV cache.
# Deliberately above what was measured here, where 16 layers used 8531 MiB in all.
FIXED_MB = 1500
RECONFIGURATIONS = 3
# Starting smaller saved nothing and cost a 22 s reload as soon as a mission read its second file.
STARTING_CONTEXT = 16384
ENGINE_CRASH = "process has terminated"


class Governor:
    def __init__(self, client, profiles=(), reserve_mb=1024, ram_reserve_gb=4.0, fixed_mb=FIXED_MB,
                 sample=resources.sample, on_event=None):
        self.client, self.profiles = client, list(profiles)
        self.reserve_mb, self.ram_reserve_gb, self.fixed_mb = reserve_mb, ram_reserve_gb, fixed_mb
        self.sample, self.on_event = sample, on_event or (lambda *a: None)
        self.ceiling = client.context
        self.choice, self.shape, self.digest = None, None, ""
        self.watch = None
        self.collapsed = False
        self.avoid = set()
        # True while a load this manager asked for, with nothing resident at the time, is still there. It is set
        # before the request, since a load survives a reply that never arrives. Another program's model is left alone.
        self.owns = False
        self.history = []

    @property
    def model(self):
        return self.client.model

    @property
    def not_after(self):
        return self.client.not_after

    @not_after.setter
    def not_after(self, value):
        self.client.not_after = value

    def describe(self):
        if self.shape is None:
            tags = {m["name"]: m for m in self.client.request("/api/tags")["models"]}
            if self.model not in tags:
                raise RuntimeError("model is not installed: " + self.model)
            self.digest = tags[self.model].get("digest", "")
            self.shape = placement.shape_from(self.client.show(), tags[self.model].get("size", 0))

    def configure(self, context, why):
        """Choose for the memory free now, counting what the current load would give back."""
        self.describe()
        resident = self.client.vram_held()
        if not resident:
            # Nothing is loaded, whatever we asked for before: the engine may have evicted it.
            self.owns = False
        held = resident if self.owns else 0
        readings = self.sample()
        if "vram_total_mb" not in readings:
            self.history.append({"why": why, "choice": "unchanged", "reason": "video memory cannot be read"})
            self.client.context = context
            return False
        free = readings["vram_total_mb"] - readings["vram_used_mb"] + held
        choice = placement.choose(self.profiles, self.shape, self.digest, free, context, self.reserve_mb,
                                  self.fixed_mb, self.avoid)
        changed = self.choice is None or (choice.num_gpu, choice.context) != (self.choice.num_gpu, self.choice.context)
        if changed:
            placement.require_room(self.shape, choice, readings.get("ram_free_gb"), readings.get("commit_free_gb"),
                                   self.choice if self.owns else None, self.ram_reserve_gb)
            if self.owns:
                self.client.unload()
                self.owns = False
            self.client.context = choice.context
            if choice.num_gpu is None:
                self.client.options.pop("num_gpu", None)
            else:
                self.client.options["num_gpu"] = choice.num_gpu
            self.watch = placement.Watch(choice.expected_tps)
            self.on_event("resources", f"{why}: {choice.name}, context {choice.context} ({choice.reason})")
        self.choice = choice
        self.history.append({"why": why, "choice": choice.name, "context": choice.context, "source": choice.source,
                             "free_vram_mb": round(free), "reason": choice.reason, "applied": changed})
        return changed

    def chat(self, messages, think=False, tokens=512, structured=False, tools=None):
        size = len(json.dumps(messages, ensure_ascii=False)) + len(json.dumps(tools or [], ensure_ascii=False))
        current = self.choice.context if self.choice else min(STARTING_CONTEXT, self.ceiling)
        context = placement.context_for(size, tokens, self.ceiling, current)
        if self.choice is None:
            self.configure(context, "first load")
        elif self.collapsed:
            self.collapsed = False
            self.avoid.add(self.choice.name)
            try:
                self.configure(context, "decode speed collapsed")
            except placement.ResourceExhausted as error:
                # Optional: the slow load still works, and moving it would need memory that is not there.
                self.history.append({"why": "kept the slow load", "choice": self.choice.name, "reason": str(error)})
        elif context != self.choice.context:
            self.configure(context, "context grew")
        request = {"think": think, "tokens": tokens, "structured": structured, "tools": tools}
        try:
            reply = self.send(messages, request)
        except ModelTimeout as error:
            past_deadline = self.client.not_after is not None and time.monotonic() >= self.client.not_after - 1
            # The mission's own ceiling, or nothing to change: reloading would not help.
            if past_deadline or self.choice is None:
                raise
            if len([h for h in self.history if h["why"] == "reply timed out"]) >= RECONFIGURATIONS:
                raise
            self.avoid.add(self.choice.name)
            if not self.configure(context, "reply timed out"):
                raise error
            reply = self.send(messages, request)
        except RuntimeError as error:
            if ENGINE_CRASH not in str(error) or self.choice is None:
                raise
            reply = self.after_crash(messages, request, context, error)
        speed, collapsed = self.watch.observe(reply.get("eval_count"), reply.get("eval_duration", 0) / 1e9) \
            if self.watch else (None, False)
        if collapsed and len([h for h in self.history if h["why"] == "decode speed collapsed"]) < RECONFIGURATIONS:
            self.collapsed = True
            self.on_event("resources", f"decode speed fell to {speed:.1f} t/s; the next request reconfigures")
        reply["placement"] = {"choice": self.choice.name if self.choice else "unchanged", "context": self.client.context}
        return reply

    def after_crash(self, messages, request, context, error):
        """The engine process died, as observed when loading under memory pressure. Try elsewhere, once."""
        if any(h["why"] == "engine crashed" for h in self.history):
            raise placement.ResourceExhausted(f"the engine crashed twice: {str(error)[:300]}") from error
        self.avoid.add(self.choice.name)
        if not self.configure(context, "engine crashed"):
            self.history.append({"why": "engine crashed", "choice": self.choice.name, "reason": "no other placement"})
        try:
            return self.send(messages, request)
        except RuntimeError as again:
            if ENGINE_CRASH not in str(again):
                raise
            raise placement.ResourceExhausted(f"the engine crashed twice: {str(again)[:300]}") from again

    def send(self, messages, request):
        if not self.owns and not self.client.vram_held():
            self.owns = True
        return self.client.chat(messages, **request)

    def release(self):
        """Give the memory back, if this manager is the one that took it."""
        if self.owns and self.client.vram_held():
            self.client.unload()
        self.owns, self.choice = False, None
