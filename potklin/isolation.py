"""Run declared commands inside a Docker container. If it cannot, it refuses: never a silent host fallback."""
import os
import re
import subprocess
import sys
import uuid
from pathlib import Path
from .mods import is_protected_name
from .programs import find_program
from .tree import walk

LIMIT = re.compile(r"[1-9]\d{0,5}[mg]")
HOST_WARNING = ("commands run directly on this machine with your user's file, network and process access; "
                "this is not isolation")


def host_report():
    return {"backend": "host", "isolated": False, "warning": HOST_WARNING}


class DockerSandbox:
    def __init__(self, image, memory="2g", cpus=2.0, pids=256, readonly_workspace=False, program=None, root=None):
        if not isinstance(image, str) or not image or image.startswith("-") or any(c.isspace() for c in image):
            raise ValueError("invalid sandbox image")
        if not LIMIT.fullmatch(memory) or not 0.1 <= cpus <= 64 or not 16 <= pids <= 4096:
            raise ValueError("invalid sandbox limits")
        self.image, self.memory, self.cpus, self.pids = image, memory, cpus, pids
        self.readonly_workspace, self.protected = readonly_workspace, ()
        self.program = program or find_program("docker", root)
        found = self.docker("image", "inspect", "--format", "{{.Id}}", image)
        if found.returncode:
            raise RuntimeError(f"sandbox unavailable: {found.stderr.strip()[:300] or 'docker failed'}. "
                               f"Start Docker and pull the image yourself: docker pull {image}")
        self.image_id = found.stdout.strip()

    def docker(self, *args):
        return subprocess.run([self.program, *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=60)

    def report(self):
        return {"backend": "docker", "isolated": True, "image": self.image, "image_id": self.image_id,
                "network": "none", "memory": self.memory, "cpus": self.cpus, "pids": self.pids,
                "workspace": "read-only" if self.readonly_workspace else "read-write"}

    def masks(self, root):
        """Secrets become empty files, repository metadata and protected paths become read-only."""
        mounts = []
        top = Path(root)
        git = top / ".git"
        if git.exists():
            mounts.append(self.mount(git, ".git", True))
        for relative, path in walk(top, frozenset({".git", "node_modules", ".venv", "venv"})):
            if any(is_protected_name(part) for part in relative.split("/")) and path.is_file():
                mounts.append(f"type=bind,source={os.devnull if os.name != 'nt' else self.empty()},"
                              f"target=/workspace/{relative},readonly")
        for relative in self.protected:
            path = top / relative
            if path.exists():
                mounts.append(self.mount(path, relative, True))
        return mounts

    def empty(self):
        file = Path.home() / ".potklin" / "empty"
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(b"")
        return file

    @staticmethod
    def mount(source, relative, readonly):
        if "," in str(source) or "," in relative:
            raise ValueError("sandbox mounts cannot hold a comma in a path")
        target = "/workspace" + ("/" + relative if relative else "")
        return f"type=bind,source={source},target={target}" + (",readonly" if readonly else "")

    def command(self, root, argv):
        """Return the host command line and the container name."""
        name = "potklin-" + uuid.uuid4().hex
        user = "65534:65534" if sys.platform == "win32" else f"{os.getuid()}:{os.getgid()}"
        line = [self.program, "run", "--rm", "--name", name, "--pull", "never", "--init",
                "--network", "none", "--read-only", "--tmpfs", "/tmp:rw,exec,size=256m",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--pids-limit", str(self.pids),
                "--memory", self.memory, "--memory-swap", self.memory, "--cpus", str(self.cpus), "--user", user,
                "--env", "HOME=/tmp", "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "PYTHONIOENCODING=utf-8",
                "--mount", self.mount(Path(root), "", self.readonly_workspace)]
        for spec in self.masks(root):
            line += ["--mount", spec]
        return line + ["--workdir", "/workspace", "--entrypoint", argv[0], self.image, *argv[1:]], name

    def remove(self, name):
        self.docker("rm", "--force", name)
