"""Runs deploy.ps1 with a stand-in for ssh, in each kind of PowerShell that is installed."""

import base64
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = "[talk]\r\ngroup = Zoë's desk; $HOME & `more`".encode()

SSH = """
import json, os, sys
with open(os.path.join(os.path.dirname(__file__), "sent.json"), "w") as handle:
    json.dump([sys.argv[1:], sys.stdin.buffer.read().decode("ascii")], handle)
sys.exit(7)
"""


class WindowsPowerShellTest(unittest.TestCase):
    powershell = "powershell"

    def setUp(self):
        if not shutil.which(self.powershell):
            self.skipTest("%s is not installed" % self.powershell)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        os.mkdir(self.path("g722"))
        for name in ("deploy.ps1", "talk_ims.py", "g722/mod_g722.so"):
            shutil.copyfile(os.path.join(ROOT, name), self.path(name))
        self.write("ssh.py", SSH.encode())
        self.write("ssh.cmd", ('@"%s" "%%~dp0ssh.py" %%*' % sys.executable).encode())
        self.write("ssh", ('#!/bin/sh\nexec "%s" "$0.py" "$@"\n' % sys.executable).encode())
        os.chmod(self.path("ssh"), 0o755)

    def path(self, name):
        return os.path.join(self.folder, name)

    def write(self, name, content):
        with open(self.path(name), "wb") as handle:
            handle.write(content)

    def deploy(self, *arguments):
        """Run the script and return its exit code, and what ssh was given: arguments and input."""
        done = subprocess.run(
            [shutil.which(self.powershell), "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", self.path("deploy.ps1"), *arguments, "-Router", "192.0.2.1"],
            env={**os.environ, "PATH": self.folder + os.pathsep + os.environ["PATH"]},
            stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        if not os.path.exists(self.path("sent.json")):
            return done.returncode, None, done.stderr.decode(errors="replace")
        with open(self.path("sent.json")) as handle:
            return done.returncode, *json.load(handle)

    def files(self, script):
        """The files in what was sent."""
        copies = re.findall(r"echo (\S+) \| base64 -d \| gunzip > (\S+);", script)
        return {name: gzip.decompress(base64.b64decode(data, validate=True)) for data, name in copies}

    def test_install(self):
        self.write("config.ini", CONFIG)
        code, arguments, script = self.deploy("install", "-IgnoreMacCheck")
        self.assertEqual(code, 7)
        self.assertEqual(arguments, ["root@192.0.2.1", "sh"])
        self.assertRegex(script, r"^\{ .*; \} #\r?\n$")
        self.assertIn("; python3 talk_ims.py install --ignore-mac-check < /dev/null; }", script)
        files = self.files(script)
        self.assertEqual(sorted(files), ["config.ini", "mod_g722.so", "talk_ims.py"])
        self.assertEqual(files["config.ini"], CONFIG)
        for name in ("talk_ims.py", "g722/mod_g722.so"):
            with open(self.path(name), "rb") as handle:
                self.assertEqual(files[os.path.basename(name)], handle.read())

    def test_other_actions_need_less(self):
        _, arguments, script = self.deploy("status", "-User", "admin")
        self.assertEqual(arguments, ["admin@192.0.2.1", "sh"])
        self.assertIn("; python3 talk_ims.py status < /dev/null; }", script)
        self.assertEqual(sorted(self.files(script)), ["talk_ims.py"])

    def test_install_without_settings(self):
        code, arguments, message = self.deploy("install")
        self.assertEqual((code, arguments), (1, None))
        self.assertIn("config.ini not found", message)


class PowerShell7Test(WindowsPowerShellTest):
    powershell = "pwsh"


if __name__ == "__main__":
    unittest.main()
