"""User-declared commands. The model picks a name; it never writes a command line.

Without a sandbox, a command that runs workspace code runs whatever the mission wrote, as you.
"""
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from .containment import contain
from .isolation import host_report
from .programs import candidates
from .watchdog import ResourceSuspend

NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,39}")
SECRET = re.compile(r"TOKEN|SECRET|PASS|CREDENTIAL|KEY|COOKIE|AUTH|SESSION|(^|_)PAT($|_)", re.I)
URL_WITH_PASSWORD = re.compile(r"://[^/@\s:]*:[^/@\s]+@")
OUTPUT_TAIL = 4000
# Output goes to a temporary file: without a ceiling a looping command fills the disk until its timeout.
MAX_OUTPUT = 20_000_000


def clean_environment(source):
    env = {k: v for k, v in source.items()
           if not SECRET.search(k) and not URL_WITH_PASSWORD.search(v) and not k.upper().startswith("GIT_")}
    # Stale bytecode could make a test pass or fail against an older source.
    env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8", NoDefaultCurrentDirectoryInExePath="1")
    return env


def kill_tree(process):
    if sys.platform == "win32":
        taskkill = Path(os.environ["SystemRoot"]) / "System32" / "taskkill.exe"
        subprocess.run([str(taskkill), "/T", "/F", "/PID", str(process.pid)], capture_output=True, timeout=30)
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.kill()
    process.wait(timeout=30)


class CommandSet:
    def __init__(self, root, commands, timeout=120, sandbox=None):
        self.root = Path(root).resolve(strict=True)
        self.sandbox = sandbox
        # Ceilings of the mission in progress, when there is one.
        self.limits = None
        # Returns a reason to kill a running command now, or None.
        self.abort = None
        self.tail = OUTPUT_TAIL
        if not 1 <= timeout <= 3600:
            raise ValueError("command timeout must be 1..3600 seconds")
        self.timeout = timeout
        if not isinstance(commands, dict) or not 1 <= len(commands) <= 32:
            raise ValueError("commands must be an object with 1..32 entries")
        self._commands = {name: self._resolve(name, argv) for name, argv in commands.items()}
        # As written, before resolution: this is what identifies a command set from one run to the next.
        self.declared = {name: list(argv) for name, argv in commands.items()}

    def _resolve(self, name, argv):
        if not NAME.fullmatch(name):
            raise ValueError("invalid command name: " + name)
        if not isinstance(argv, list) or not argv or any(not isinstance(a, str) or not a or "\x00" in a for a in argv):
            raise ValueError("command must be a non-empty list of strings: " + name)
        program = argv[0]
        if self.sandbox is not None:
            # Resolved inside the image: a host path would mean nothing there.
            return tuple(argv)
        if Path(program).is_absolute():
            found = program if Path(program).is_file() else None
        elif Path(program).name != program:
            raise ValueError("use a bare program name or an absolute path: " + name)
        else:
            found = next(candidates(program), None)
            # A mission could rewrite a program that lives in its workspace.
            if found and found.resolve().is_relative_to(self.root):
                raise PermissionError("program resolves inside the workspace; give its absolute path: " + program)
        if not found:
            raise ValueError("program not found: " + program)
        return (str(Path(found).absolute()), *argv[1:])

    @classmethod
    def load(cls, file, root, timeout=120, sandbox=None):
        return cls(root, json.loads(Path(file).read_text(encoding="utf-8-sig")), timeout, sandbox)

    def isolation(self):
        return host_report() if self.sandbox is None else self.sandbox.report()

    def _wait(self, process, sink):
        """Return (timed out, wrote too much)."""
        deadline = time.monotonic() + self.timeout
        if self.limits is not None:
            deadline = min(deadline, time.monotonic() + self.limits.remaining())
        while True:
            try:
                process.wait(timeout=max(0.01, min(0.2, deadline - time.monotonic())))
                return False, False
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    return True, False
                if os.fstat(sink.fileno()).st_size > MAX_OUTPUT:
                    return False, True
                if self.limits is not None and self.limits.breached_while_running():
                    return True, False
                if self.abort is not None and self.abort():
                    # A command cut for memory proves nothing either way: the mission suspends.
                    raise ResourceSuspend("command stopped: " + self.abort_reason())

    def abort_reason(self):
        return (self.abort() if self.abort is not None else None) or "memory critical"

    def _stop(self, process, container):
        # Killing the client leaves the container running, so it goes first.
        try:
            if container:
                self.sandbox.remove(container)
        finally:
            kill_tree(process)

    @property
    def names(self):
        return sorted(self._commands)

    def run(self, name):
        if name not in self._commands:
            raise ValueError("unknown command; available: " + ", ".join(self.names))
        if self.sandbox is None:
            line, container, env = self._commands[name], None, clean_environment(os.environ)
        else:
            # This environment is for the docker client; the container only gets what the sandbox lists.
            line, container = self.sandbox.command(self.root, self._commands[name])
            env = dict(os.environ)
        with tempfile.TemporaryFile() as sink:
            process = subprocess.Popen(line, cwd=self.root, shell=False, stdin=subprocess.DEVNULL,
                                       stdout=sink, stderr=subprocess.STDOUT, env=env,
                                       start_new_session=sys.platform != "win32")
            release = None
            try:
                release = contain(process)
                timed_out, flooded = self._wait(process, sink)
                if timed_out or flooded:
                    self._stop(process, container)
            except BaseException:
                self._stop(process, container)
                raise
            finally:
                if release:
                    release()
            size = sink.seek(0, os.SEEK_END)
            sink.seek(max(0, size - self.tail))
            output = sink.read().decode("utf-8", errors="replace")
        if container and not timed_out and not flooded and process.returncode == 125 and "docker:" in output:
            raise RuntimeError("sandbox failed to start: " + output[-300:])
        return {"name": name, "exit_code": -1 if timed_out or flooded else process.returncode, "timed_out": timed_out,
                "output_limit_hit": flooded, "output": output, "output_truncated": size > self.tail}
