import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock
from potklin.execution import CommandSet
from potklin.isolation import DockerSandbox
from potklin.staging import Stage

IMAGE = os.environ.get("POTKLIN_TEST_IMAGE", "python:3.12-slim")


def available():
    try:
        DockerSandbox(IMAGE)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


class FakeDocker(DockerSandbox):
    code = 0

    def docker(self, *args):
        return mock.Mock(returncode=self.code, stdout="sha256:abc\n", stderr="No such image")


class CommandLine(unittest.TestCase):
    def test_a_missing_image_is_refused_not_replaced_by_the_host(self):
        class Missing(FakeDocker):
            code = 1

        with self.assertRaisesRegex(RuntimeError, "sandbox unavailable"):
            Missing("python:3.12-slim", program=sys.executable)

    def test_bad_settings_are_rejected(self):
        for image, options in (("--privileged", {}), ("a b", {}), ("ok", {"memory": "2g --privileged"}),
                               ("ok", {"cpus": 0}), ("ok", {"pids": 1})):
            with self.assertRaises(ValueError):
                FakeDocker(image, program=sys.executable, **options)

    def test_the_command_line_is_restrictive(self):
        with tempfile.TemporaryDirectory() as tmp:
            line, name = FakeDocker("img", program=sys.executable).command(tmp, ("python", "-V"))
        text = " ".join(line)
        for flag in ("--network none", "--read-only", "--cap-drop ALL", "no-new-privileges", "--pull never",
                     "--pids-limit 256", "--memory 2g", "--rm", "--entrypoint python"):
            self.assertIn(flag, text)
        self.assertIn(name, line)
        self.assertNotIn("--privileged", line)
        self.assertEqual(line[-2:], ["sha256:abc", "-V"])


@unittest.skipUnless(available(), f"Docker with a local {IMAGE} image is not available")
class RealContainer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name).resolve()
        self.source = self.root = base / "project"
        self.root.mkdir()
        (self.root / ".env").write_text("API_KEY=topsecret", encoding="utf-8")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("[core]", encoding="utf-8")
        (self.root / "tests").mkdir()
        (self.root / "tests" / "keep.py").write_text("x = 1\n", encoding="utf-8")
        (base / "outside.txt").write_text("host secret", encoding="utf-8")
        self.root = Stage.create(self.source, base / "state", clean=True).tree

    def tearDown(self):
        self.tmp.cleanup()

    def run_python(self, code, timeout=60, **options):
        sandbox = DockerSandbox(IMAGE, **options)
        sandbox.protected = ("tests",)
        commands = CommandSet(self.root, {"probe": ["python", "-c", code]}, timeout, sandbox)
        return commands.run("probe")

    def assert_blocked(self, code):
        result = self.run_python(code)
        self.assertNotEqual(result["exit_code"], 0, result["output"])
        return result["output"]

    def test_it_runs_and_sees_the_workspace(self):
        result = self.run_python("open('made.txt','w').write('ok'); print(open('tests/keep.py').read())")
        self.assertEqual(result["exit_code"], 0, result["output"])
        self.assertEqual((self.root / "made.txt").read_text(), "ok")

    def test_there_is_no_network(self):
        self.assert_blocked("import socket; socket.create_connection(('1.1.1.1', 53), 5)")

    def test_host_files_and_variables_are_invisible(self):
        with mock.patch.dict(os.environ, {"POTKLIN_PROBE": "leaked"}):
            result = self.run_python("import os, glob; print(os.environ.get('POTKLIN_PROBE'), "
                                     "os.path.exists('/workspace/../outside.txt'), glob.glob('/mnt/*'), "
                                     "os.path.exists('/var/run/docker.sock'), os.getuid())")
        self.assertTrue(result["output"].startswith("None False [] False "), result["output"])
        self.assertNotEqual(result["output"].split()[-1], "0")

    def test_workspace_secrets_and_repository_data_are_not_there(self):
        result = self.run_python("import os; print([n for n in ('.env', '.ENV', '.git') if os.path.exists(n)])")
        self.assertEqual(result["output"].strip(), "[]")

    def test_protected_paths_and_system_are_read_only(self):
        for path in ("tests/keep.py", "/etc/passwd"):
            self.assert_blocked(f"open({path!r}, 'a').write('x')")
        self.assertEqual((self.root / "tests" / "keep.py").read_text(), "x = 1\n")
        self.assertEqual((self.source / ".env").read_text(), "API_KEY=topsecret")

    def test_a_read_only_workspace_cannot_be_written(self):
        result = self.run_python("open('made.txt','w').write('x')", readonly_workspace=True)
        self.assertNotEqual(result["exit_code"], 0)
        self.assertFalse((self.root / "made.txt").exists())

    def test_memory_is_limited(self):
        result = self.run_python("x = bytearray(600 * 1024 * 1024); print('allocated')", memory="128m")
        self.assertNotEqual(result["exit_code"], 0, result["output"])

    def test_one_file_cannot_fill_the_disk(self):
        self.assert_blocked("f = open('big', 'wb'); f.seek(600 * 1024 * 1024); f.write(b'x'); f.close()")

    def test_a_child_does_not_outlive_the_command(self):
        spawn = ("import subprocess; subprocess.Popen(['python', '-c', "
                 "\"import time; time.sleep(2); open('late.txt','w').write('x')\"])")
        self.assertEqual(self.run_python(spawn)["exit_code"], 0)
        time.sleep(4)
        self.assertFalse((self.root / "late.txt").exists())

    def test_process_count_is_limited(self):
        code = ("import subprocess, sys\n"
                "kids = []\n"
                "try:\n"
                "    for _ in range(200):\n"
                "        kids.append(subprocess.Popen(['sleep', '20']))\n"
                "except OSError:\n"
                "    print('limited', len(kids)); sys.exit(0)\n"
                "sys.exit(1)\n")
        result = self.run_python(code, pids=32)
        self.assertIn("limited", result["output"])

    def test_a_timeout_removes_the_container_and_its_children(self):
        result = self.run_python("import subprocess, time; subprocess.Popen(['sleep', '60']); time.sleep(60)", timeout=3)
        self.assertTrue(result["timed_out"])
        sandbox = DockerSandbox(IMAGE)
        left = sandbox.docker("ps", "-a", "--filter", "label=io.potklin.sandbox=1",
                              "--format", "{{.Names}}").stdout.strip()
        self.assertEqual(left, "")


if __name__ == "__main__":
    unittest.main()
