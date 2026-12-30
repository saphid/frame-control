"""Imported first by every test module: nothing a test does reaches this person's
app data, their ~/.ssh, their headset, their telemetry, or the shared compatibility
database.

Must run before any ui module is imported, since those read these at import time.
The variables are set in os.environ, so servers and scripts the tests start
inherit them too (they pass {**os.environ, ...}).
"""
import atexit
import os
import shlex
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

import headset_guard

# The environment and real ~/.ssh from before the changes below: test_sandbox
# reruns tests from that environment and checks ~/.ssh is left alone.
ORIGINAL_ENV = dict(os.environ)
REAL_SSH_DIR = Path.home() / ".ssh"

_dir = tempfile.mkdtemp(prefix="frame-control-tests-")
atexit.register(shutil.rmtree, _dir, ignore_errors=True)
os.environ["FRAME_CONTROL_DATA_DIR"] = _dir
os.environ["FRAME_CONTROL_TELEMETRY"] = "0"
# A maintainer's machine holds the database key; send anything that slips through nowhere.
os.environ["FRAME_COMPAT_DB_URL"] = "http://127.0.0.1:9"
os.environ["FRAME_COMPAT_SEARCH_REPORTS"] = "0"  # server subprocesses never start real report readers

# A throwaway home, so Path.home() / "~" land here: ~/.ssh (config, host-key pins,
# its lock file) and the other per-user folders some modules use. A server started
# without FRAME_CONTROL_SSH_DIR used to import the real ~/.ssh/config and seed a pin
# into the real ~/.ssh/frame-control-hosts on every run.
#
# tests/e2e must not import this (directly or through a test_* module): they run in
# a throwaway container whose real ~/.ssh points `ssh frame` at the fake Frame, and
# OpenSSH finds ~/.ssh from the password database, not $HOME. Shared helpers they
# need live in sandbox-free modules such as apk_fixtures.py.
HOME = os.path.join(_dir, "home")
SSH_DIR = os.path.join(HOME, ".ssh")
os.makedirs(SSH_DIR, mode=0o700)
os.environ["HOME"] = HOME
os.environ["USERPROFILE"] = HOME  # Path.home() on Windows
os.environ["FRAME_CONTROL_SSH_DIR"] = SSH_DIR  # frame_devices.ssh_dir(), frame_connect.SSH_DIR
# The per-user folders that don't follow HOME when these are set: frame_host.cache_dir()
# (servers warm indexes there and sweep its staging folders) and data_dir()'s fallbacks.
for _name, _sub in (("LOCALAPPDATA", "AppData/Local"), ("APPDATA", "AppData/Roaming"),
                    ("XDG_CACHE_HOME", ".cache"), ("XDG_DATA_HOME", ".local/share"),
                    ("XDG_STATE_HOME", ".local/state"), ("XDG_CONFIG_HOME", ".config")):
    os.environ[_name] = os.path.join(HOME, *_sub.split("/"))

# A test may only reach this computer (headset_guard.py). A throwaway home isn't enough: OpenSSH
# finds ~/.ssh from the password database, and `frame` or `frame.local` can be looked up on the
# network, so a test could end up on this person's own Frame. A test that plays a headset puts
# its own ssh before these. Windows doesn't run a script for the name `ssh`, so only the
# connections Python makes are covered there.
GUARD = os.path.join(_dir, "headset-guard")
os.mkdir(GUARD)
headset_guard.CALLS = os.path.join(GUARD, "calls")
sys.addaudithook(headset_guard.on_event)
_guard_script = shutil.copyfile(headset_guard.__file__, os.path.join(GUARD, "sitecustomize.py"))
# Resolve both programs before installing the wrappers. A fixture can later put a
# failing python3 and an ssh that calls this guard at the front of PATH.
for _name in ("ssh", "scp", "sftp", "ssh-keyscan"):
    if os.name == "posix" and (_client := shutil.which(_name)):
        _wrapper = Path(GUARD) / _name
        _command = shlex.join([sys.executable, _guard_script, os.path.abspath(_client)])
        _wrapper.write_text(f'#!/bin/sh\nexec {_command} "$@"\n', encoding="utf-8")
        _wrapper.chmod(0o700)
for _name in ("PATH", "PYTHONPATH"):
    os.environ[_name] = os.pathsep.join(filter(None, (GUARD, os.environ.get(_name))))


def headset_calls():
    """What was refused since the last time this was asked."""
    try:
        os.replace(headset_guard.CALLS, headset_guard.CALLS + "-seen")
    except FileNotFoundError:
        return ""
    return Path(headset_guard.CALLS + "-seen").read_text(encoding="utf-8")


def _run(self, result=None, _really=unittest.TestCase.run):
    result = _really(self, result)
    if calls := headset_calls():
        result.addFailure(self, (AssertionError, AssertionError(
            f"While {self.id()} ran, or just before, something tried to reach another computer:\n{calls}"), None))
    return result


@atexit.register
def _last():  # a call after the last test: too late to fail one, so the whole run fails
    if calls := headset_calls():
        print(f"After the last test, something tried to reach another computer:\n{calls}", file=sys.stderr, flush=True)
        shutil.rmtree(_dir, ignore_errors=True)
        os._exit(1)


unittest.TestCase.run = _run
