"""Local-only model adapter. Model output is data, never executable code."""
import json
import re
import time
import urllib.error
import urllib.request
from .watchdog import ResourceSuspend

# Ollama answers HTTP 500 when it cannot parse a tool call the model wrote.
# Deliberately narrow: other 500s, such as a model that fails to load, must stay visible failures.
UNPARSEABLE = re.compile(r"(?i)xml syntax error|tool.?call pars")


class ModelReplyError(RuntimeError):
    """The server is fine; this one reply of the model was malformed."""


class ModelTimeout(RuntimeError):
    """The model stayed silent too long. `partial` says how far the reply had got."""

    def __init__(self, message, partial):
        super().__init__(message)
        self.partial = partial


def failure(path, code, detail):
    kind = ModelReplyError if path == "/api/chat" and code == 500 and UNPARSEABLE.search(detail) else RuntimeError
    return kind(f"Ollama returned HTTP {code}: {detail}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("local endpoint redirected")

class Ollama:
    def __init__(self, model, context=8192, threads=8, timeout=300, deadline=1800, options=None):
        """`timeout` bounds each silence, before the first output included; `deadline` bounds a whole reply."""
        self.model, self.context, self.threads, self.timeout = model, context, threads, timeout
        # Extra engine options, such as num_gpu for the number of layers placed on the GPU.
        self.options = dict(options or {})
        self.deadline = max(deadline, timeout)
        # A time.monotonic() instant past which no reply is awaited: the mission's own ceiling.
        self.not_after = None
        # Returns a reason to drop the reply right now, or None. Raised as ResourceSuspend.
        self.abort = None

    def open(self, path, data=None):
        if path not in {"/api/tags", "/api/chat", "/api/ps", "/api/embed", "/api/show"}:
            raise ValueError("unsupported endpoint")
        req = urllib.request.Request("http://127.0.0.1:11434" + path,
            data=None if data is None else json.dumps(data).encode(),
            headers={"Content-Type": "application/json"})
        # Never send local model data via a configured HTTP proxy.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        patience = self.timeout
        if self.not_after is not None:
            patience = min(patience, max(1.0, self.not_after - time.monotonic()))
        try:
            return opener.open(req, timeout=patience)
        except urllib.error.HTTPError as error:
            raise failure(path, error.code, error.read(300).decode("utf-8", errors="replace")) from error
        except urllib.error.URLError as error:
            raise RuntimeError(f"Ollama unreachable on 127.0.0.1:11434 ({error.reason}); start it with 'ollama serve'") from error

    def request(self, path, data=None):
        with self.open(path, data) as response:
            return json.load(response)

    def stream(self, body):
        """Collect a streamed reply into the shape of a whole one, recording when output started."""
        started, first, chunks = time.monotonic(), None, 0
        content, thinking, calls = [], [], []

        def progress():
            phase = "before any visible output" if first is None else "while generating"
            return {"phase": phase, "chunks": chunks, "first_output_s": first,
                    "wall_s": round(time.monotonic() - started, 3)}

        try:
            with self.open("/api/chat", body) as response:
                for line in response:
                    reason = self.abort() if self.abort is not None else None
                    if reason:
                        # Closing the stream stops the engine. Nothing ran on the partial reply.
                        raise ResourceSuspend("reply dropped: " + reason)
                    if not line.strip():
                        continue
                    part = json.loads(line)
                    if "error" in part:
                        raise failure("/api/chat", 500, str(part["error"])[:300])
                    message = part.get("message") or {}
                    if message.get("content") or message.get("thinking") or message.get("tool_calls"):
                        chunks += 1
                        first = round(time.monotonic() - started, 3) if first is None else first
                    content.append(message.get("content") or "")
                    thinking.append(message.get("thinking") or "")
                    calls.extend(message.get("tool_calls") or [])
                    if part.get("done"):
                        whole = {"role": "assistant", "content": "".join(content)}
                        if any(thinking):
                            whole["thinking"] = "".join(thinking)
                        if calls:
                            whole["tool_calls"] = calls
                        return {**part, "message": whole, "client": progress()}
                    late = self.not_after is not None and time.monotonic() > self.not_after
                    if late or time.monotonic() - started > self.deadline:
                        raise TimeoutError
        except TimeoutError as error:
            state = progress()
            raise ModelTimeout(f"the model reply timed out {state['phase']} after {state['wall_s']} s and "
                               f"{chunks} chunks; see --model-timeout", state) from error
        raise RuntimeError("the model stream ended before the reply was complete")

    def vram_held(self):
        """Video memory, in MiB, the engine already holds for this model."""
        loaded = self.request("/api/ps").get("models", [])
        return sum(m.get("size_vram", 0) for m in loaded if m.get("name") == self.model) // 2**20

    def unload(self, wait=120):
        """Release the model and wait until the engine no longer lists it."""
        self.request("/api/chat", {"model": self.model, "messages": [], "stream": False, "keep_alive": 0})
        end = time.monotonic() + wait
        while any(m.get("name") == self.model for m in self.request("/api/ps").get("models", [])):
            if time.monotonic() > end:
                raise RuntimeError("the engine did not release the model")
            time.sleep(1)

    def show(self):
        return self.request("/api/show", {"model": self.model})

    def models(self):
        return sorted(m["name"] for m in self.request("/api/tags")["models"])

    def chat(self, messages, think=False, tokens=512, structured=False, tools=None):
        body = {"model": self.model, "messages": messages, "stream": True,
                "think": think, "keep_alive": "30m",
                "options": {"num_ctx": self.context, "num_thread": self.threads,
                            "num_predict": tokens, "temperature": 0, "seed": 42, **self.options}}
        if structured:
            body["format"] = "json"
        if tools:
            body["tools"] = tools
        return self.stream(body)

    def embed(self, text, model):
        return self.request("/api/embed",{"model":model,"input":text,"keep_alive":"5m"})["embeddings"][0]

    def propose(self, request, tools):
        specs = [{"name": t.name, "description": t.description, "arguments": t.arguments}
                 for t in tools.values() if not t.side_effect]
        response = self.chat([
            {"role": "system", "content": "Select exactly one listed read-only tool. Return JSON with name and args only. Do not invent tools. If none applies return name null and args {}. Tools: " + json.dumps(specs)},
            {"role": "user", "content": request}], structured=True)
        raw = response["message"]["content"]
        plan = json.loads(raw)
        if not isinstance(plan, dict) or set(plan) != {"name", "args"}:
            raise ValueError("invalid plan")
        if plan["name"] is not None and not isinstance(plan["name"], str):
            raise ValueError("invalid tool name")
        name = plan["name"]
        if name is None:
            if plan["args"] != {}:
                raise ValueError("invalid empty plan")
        elif name not in tools or tools[name].side_effect:
            raise PermissionError("unavailable tool")
        elif not isinstance(plan["args"], dict) or set(plan["args"]) != set(tools[name].arguments) or any(not isinstance(v, str) or len(v) > 8192 for v in plan["args"].values()):
            raise ValueError("invalid plan arguments")
        return plan
