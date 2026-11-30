"""Run declared commands inside a Docker container. If it cannot, it refuses: never a silent host fallback."""
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from .mods import Workspace, is_protected_name
from .programs import find_program
from .tree import walk

LIMIT = re.compile(r"[1-9]\d{0,5}[mg]")
LABEL = "io.potklin.sandbox=1"
CONTAINER = re.compile(r"potklin-[0-9a-f]{32}")
MAX_FILE_BYTES = 536_870_912
HOST_WARNING = ("commands run directly on this machine with your user's file, network and process access; "
                "this is not isolation")


def host_report():
    return {"backend": "host", "isolated": False, "warning": HOST_WARNING}


class DockerSandbox:
    def __init__(self, image, memory="2g", cpus=2.0, pids=256, readonly_workspace=False, program=None, root=None,
                 pin=None):
        if not isinstance(image, str) or not image or image.startswith("-") or any(c.isspace() for c in image):
            raise ValueError("invalid sandbox image")
        if not LIMIT.fullmatch(memory) or not 0.1 <= cpus <= 64 or not 16 <= pids <= 4096:
            raise ValueError("invalid sandbox limits")
        self.image, self.memory, self.cpus, self.pids = image, memory, cpus, pids
        self.readonly_workspace, self.protected, self.checked = readonly_workspace, (), set()
        self.program = program or find_program("docker", root)
        found = self.docker("image", "inspect", "--format", "{{.Id}}", pin or image)
        if pin and (found.returncode or found.stdout.strip() != pin):
            raise RuntimeError(f"sandbox unavailable: the image this run started with ({pin}) is gone")
        if found.returncode:
            raise RuntimeError(f"sandbox unavailable: {found.stderr.strip()[:300] or 'docker failed'}. "
                               f"Start Docker and pull the image yourself: docker pull {image}")
        self.image_id = found.stdout.strip()
        if not self.image_id.startswith("sha256:"):
            raise RuntimeError("sandbox unavailable: docker did not report an image identifier")

    def docker(self, *args):
        return subprocess.run([self.program, *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=60)

    def report(self):
        return {"backend": "docker", "isolated": True, "image": self.image, "image_id": self.image_id,
                "network": "none", "memory": self.memory, "cpus": self.cpus, "pids": self.pids,
                "workspace": "read-only" if self.readonly_workspace else "read-write"}

    def require_clean(self, root):
        """A mount cannot hide every spelling of a secret on a disk that ignores case, so none may be there.

        Checked once per folder: what a command creates in the copy afterwards never leaves it.
        """
        if root in self.checked:
            return
        for relative, _ in walk(root, frozenset()):
            if any(is_protected_name(part) for part in relative.split("/")):
                raise PermissionError("the sandbox only mounts a clean copy, without secrets or repository data; found "
                                      + relative)
        self.checked.add(root)

    @staticmethod
    def mount(source, relative, readonly):
        # Docker reads this value as CSV: any of these would start another field.
        if any(c in ',"\r\n' for c in str(source) + relative):
            raise ValueError("sandbox mounts cannot hold a comma, a quote or a line break in a path")
        target = "/workspace" + ("/" + relative if relative else "")
        return f"type=bind,source={source},target={target}" + (",readonly" if readonly else "")

    def command(self, root, argv):
        """Return the host command line and the container name."""
        root = Path(root)
        self.require_clean(root)
        name = "potklin-" + uuid.uuid4().hex
        user = "65534:65534" if sys.platform == "win32" else f"{os.getuid()}:{os.getgid()}"
        # Labelled and named so that Potklin's containers can never be confused with anyone else's. They join
        # no network and create no volume.
        line = [self.program, "run", "--rm", "--name", name, "--label", LABEL, "--pull", "never", "--init",
                "--ulimit", f"fsize={MAX_FILE_BYTES}",
                "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,exec,size=256m",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", str(self.pids),
                "--memory", self.memory, "--memory-swap", self.memory, "--cpus", str(self.cpus), "--user", user,
                "--env", "HOME=/tmp", "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "PYTHONIOENCODING=utf-8",
                "--mount", self.mount(root, "", self.readonly_workspace)]
        for relative in self.protected:
            # Refuses a path that a command has since turned into a link leading out of the copy.
            path = Workspace(root).path(relative)
            if path.exists():
                line += ["--mount", self.mount(path, relative, True)]
        return line + ["--workdir", "/workspace", "--entrypoint", argv[0], self.image_id, *argv[1:]], name

    def remove(self, name):
        """Only ever a container this code started: its generated name and its label must both match."""
        if not CONTAINER.fullmatch(name):
            raise ValueError("not a Potklin container name: " + name)
        key, value = LABEL.split("=")
        found = self.docker("container", "inspect", "--format", '{{index .Config.Labels "' + key + '"}}', name)
        if found.returncode:
            return
        if found.stdout.strip() != value:
            raise PermissionError("refusing to remove a container without Potklin's label: " + name)
        self.docker("rm", "--force", name)
