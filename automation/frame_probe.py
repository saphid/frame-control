"""Sent over one SSH connection. Own the shared lock for the whole read-only check."""
import json
import math
import os
from pathlib import Path
import secrets
import signal
import subprocess
import sys
import tempfile


def game_running(proc=Path('/proc')):
    # SteamVR itself runs under reaper. Ignore only its two known app IDs.
    for path in proc.glob('[0-9]*/comm'):
        try:
            if path.read_bytes().strip() == b'reaper':
                args = path.with_name('cmdline').read_bytes().split(b'\0')
                if (len(args) < 3 or args[1] != b'SteamLaunch' or
                        args[2] not in (b'AppId=250820', b'AppId=1009850')):
                    return True
        except (FileNotFoundError, ProcessLookupError):
            continue  # The process exited while we were looking.
    return False


# Signal handlers record cancellation even while opening the lock or spawning a
# child. Only interrupt communicate(), once its cleanup is guaranteed to run.
stopping = False
waiting = False


class Stopped(Exception):
    pass


def stop(signum, frame):
    global stopping, waiting
    stopping = True
    if waiting:
        waiting = False
        raise Stopped


def capture(script, timeout):
    global waiting
    if stopping:
        raise Stopped
    with subprocess.Popen([sys.executable, '-I', '-'], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, start_new_session=os.name == 'posix') as child:
        try:
            waiting = True
            if stopping:
                raise Stopped
            output, _ = child.communicate(script.encode(), timeout=timeout)
            return subprocess.CompletedProcess(child.args, child.returncode, stdout=output)
        finally:
            waiting = False
            # Tools can outlive a successful check by closing their pipes.
            if os.name == 'posix':
                try:
                    os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                child.kill()
            child.wait()
            if sys.platform.startswith('linux'):
                try:
                    while True:
                        os.waitpid(-child.pid, 0)
                except ChildProcessError:
                    pass


def ready(preflight):
    sample = capture(preflight, 18)
    sample.check_returncode()
    data = json.loads(sample.stdout)
    if not isinstance(data, dict):
        return False
    proximity = data.get('proximity')
    battery = data.get('battery')
    if not (data.get('idle') is True and data.get('activity') == 3 and isinstance(proximity, list) and proximity and
            all(type(x) in (int, float) and math.isfinite(x) and 0 <= x <= 10 for x in proximity) and
            isinstance(battery, list) and battery and all(type(x) in (int, float) and 20 <= x <= 100 for x in battery)):
        return False
    return not game_running()


def run(lock, preflight, check):
    token = 'frame-queue-' + secrets.token_hex(16)
    owner = lock / 'owner'
    # Prepare the token before taking the directory. Even a partial write or
    # failed flush leaves no public lock. link() cannot overwrite an owner.
    with tempfile.TemporaryDirectory(dir=lock.parent) as scratch:
        staged = Path(scratch) / 'token'
        staged.write_text(token)
        try:
            lock.mkdir(mode=0o700)
        except FileExistsError:
            return 'queued', 'headset locked'
        try:
            os.link(staged, owner)
        except OSError:
            lock.rmdir()
            raise
        try:
            outcome = measure(preflight, check)
        finally:
            owned = not owner.is_symlink() and owner.samefile(staged) and owner.read_text() == token
            if owned:
                owner.unlink()
                lock.rmdir()
        return outcome if owned else ('failed', 'lock ownership changed')


def measure(preflight, check):
    try:
        if not ready(preflight):
            return 'queued', 'waiting for standby, no game, unworn and charged'
        try:
            result = capture(check, 25)
        except subprocess.TimeoutExpired:
            return 'failed', 'check timed out'
        if not ready(preflight):
            return 'queued', 'headset state changed'
    except (OSError, ValueError, subprocess.SubprocessError):
        return 'queued', 'headset state unavailable'
    if result.returncode:
        return 'failed', f'check exited {result.returncode}'
    try:
        return 'passed', result.stdout.decode('utf-8').strip()[:512]
    except UnicodeDecodeError:
        return 'failed', 'invalid check output'


def main(preflight, check):
    for name in ('SIGHUP', 'SIGTERM', 'SIGINT'):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), stop)
    if sys.platform.startswith('linux'):
        # Adopt grandchildren so capture() can reap them before releasing the lock.
        import ctypes
        if ctypes.CDLL(None).prctl(36, 1, 0, 0, 0):  # PR_SET_CHILD_SUBREAPER
            raise OSError('cannot supervise check processes')
    if Path('/usr/local/lib/fakeframe/fakeframe_state.py').exists():
        result = 'failed', 'simulated device'
    else:
        try:
            result = run(Path('/tmp/frame-test.lock'), preflight, check)
        except Stopped:
            result = 'queued', 'probe interrupted'
    print(json.dumps(result))
