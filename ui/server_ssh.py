"""SSH transport, headset routing, background jobs, and large file transfers for ui/server.py.

Stdlib only; binds to `server` when imported by `ui/server.py` so existing
monkeypatches on `server.<attr>` continue to apply seamlessly, while also
supporting direct standalone imports.
"""
import contextlib
import hashlib
import math
import os
import queue
import re
import secrets
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs

# Ensure sibling modules under ui/ are importable even under `python3 -I`.
_HERE_DIR = str(Path(__file__).resolve().parent)
if _HERE_DIR not in sys.path:
    sys.path.insert(0, _HERE_DIR)

from apk_sources import SourceError  # noqa: E402
import frame_android  # noqa: E402
import frame_catalog  # noqa: E402
import frame_devices  # noqa: E402
import frame_host  # noqa: E402
import frame_link  # noqa: E402
import frame_telemetry  # noqa: E402

_MISSING = object()
_VALUE_TYPES = (int, float, str, bool)


def _same_value(a, b):
    """Compare binding values safely: identity for objects, value equality for exact primitives."""
    if a is b:
        return True
    ta = type(a)
    if ta is type(b) and ta in _VALUE_TYPES:
        if ta is float:
            if math.isnan(a) and math.isnan(b):
                return True
            return a == b and math.copysign(1.0, a) == math.copysign(1.0, b)
        return a == b
    return False


class _Binding:
    """Resolve attributes dynamically against a bound facade module (`server`).

    When `server` binds to a submodule, reading prefers whichever namespace was
    monkeypatched or updated away from the synced baseline, and writing updates
    both namespaces. Standalone imports work without `server` loaded.
    """

    def __init__(self, namespace, fallback=None):
        self._ns = namespace
        self._fallback = fallback
        self._bound = None
        self._synced = {}

    def bind(self, module):
        self._bound = module
        self._synced.clear()
        for name, val in self._ns.items():
            if not name.startswith("__"):
                self._synced[name] = val
        for name, val in vars(module).items():
            if not name.startswith("__") and name not in self._synced:
                self._synced[name] = val

    def get(self, name):
        # Read `_synced` before `_ns` and `bound` (reverse of `set()`'s commit
        # order: `bound` -> `_ns` -> `_synced`) so concurrent lock-free reads
        # observe monotonic old -> new transitions without flickering back.
        last = self._synced.get(name, _MISSING)
        lval = self._ns.get(name, _MISSING)
        if lval is _MISSING and self._fallback is not None and hasattr(self._fallback, name):
            return self._fallback._binding.get(name)
        bound = self._bound
        if bound is None:
            if lval is _MISSING:
                raise AttributeError(name)
            return lval
        sval = getattr(bound, name, _MISSING)
        if sval is _MISSING:
            if lval is _MISSING:
                raise AttributeError(name)
            return lval
        if lval is _MISSING or _same_value(sval, lval):
            return sval
        if not _same_value(sval, last):
            return sval
        return lval

    def get_optional(self, name, default=None):
        try:
            return self.get(name)
        except AttributeError:
            return default

    def set(self, name, value):
        if name not in self._ns and self._fallback is not None and hasattr(self._fallback, name):
            self._fallback._binding.set(name, value)
            return
        bound = self._bound
        if bound is not None:
            sval = getattr(bound, name, _MISSING)
            last = self._synced.get(name, _MISSING)
            if sval is not _MISSING and last is not _MISSING and not _same_value(sval, last):
                # `bound` is monkeypatched away from the synced baseline: keep the
                # write isolated to `bound` so exiting the patch restores both cleanly.
                setattr(bound, name, value)
                return
            lval = self._ns.get(name, _MISSING)
            if lval is not _MISSING and last is not _MISSING and not _same_value(lval, last):
                # `_ns` is monkeypatched away from the synced baseline: keep the
                # write isolated to `_ns` so exiting the patch restores both cleanly.
                self._ns[name] = value
                return
            # Update `bound` before `_ns` and `_synced` so concurrent lock-free
            # readers observe monotonic old -> new -> new -> new without flicker.
            setattr(bound, name, value)
        if name in self._ns:
            self._ns[name] = value
        self._synced[name] = value


_binding = _Binding(globals())
_get = _binding.get
_get_optional = _binding.get_optional
_set = _binding.set


def bind(module):
    """Bind this module's dynamic hook lookups to the `server` facade module."""
    _binding.bind(module)


HERE = Path(__file__).resolve().parent
# On the Frame itself, every `ssh frame COMMAND` the server and its helpers run
# goes to local-bin/ssh, which runs COMMAND here instead, so one code path serves
# both. Nothing listens beyond 127.0.0.1; the phone reaches it through SSH.
LOCAL = os.environ.get("FRAME_LOCAL") == "1"
HEADSET_RUNTIME = LOCAL and os.environ.get("FRAME_HEADSET_RUNTIME") == "1"
LOCAL_WRAPPER = HERE / "local-bin" / "ssh"
LOCAL_BIN_PREFIX = "frame-local-"
if LOCAL:
    if (LOCAL_WRAPPER.parent.is_symlink() or LOCAL_WRAPPER.is_symlink() or not LOCAL_WRAPPER.is_file()
            or not os.access(LOCAL_WRAPPER, os.X_OK)):
        sys.exit("Frame Control needs its local-bin/ssh file to run on the headset.")
    # Some helpers (including rsync) invoke bare ssh. Pin those calls to the
    # same absolute file even if the app folder disappears during a request.
    # The system temporary directory can be mounted with execution disabled.
    frame_host.cache_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    local_bin = tempfile.TemporaryDirectory(prefix=f"{LOCAL_BIN_PREFIX}{os.getpid()}-", dir=frame_host.cache_dir())
    _shim = Path(local_bin.name) / "ssh"
    _shim.write_text('#!/bin/sh\nexec ' + shlex.quote(str(LOCAL_WRAPPER)) + ' "$@"\n')
    _shim.chmod(0o700)
    # scp starts its own system SSH client and has no local implementation.
    _scp = Path(local_bin.name) / "scp"
    _scp.write_text("#!/bin/sh\nexit 1\n")
    _scp.chmod(0o700)
    if os.pathsep in local_bin.name or not os.access(_shim, os.X_OK) or not os.access(_scp, os.X_OK):
        sys.exit("Frame Control cannot run its local commands on this headset.")
    os.environ["PATH"] = local_bin.name + os.pathsep + os.environ.get("PATH", "")
DEVICE = os.environ.get("FRAME_DEVICE") or "phone"
# What the Frame's KDE Connect calls this device (keyboard and trackpad).
INPUT_NAME = DEVICE if LOCAL else socket.gethostname().split(".")[0]
FRAME = os.environ.get("FRAME_ALIAS", "frame")
FRAME_FROM_ENV = "FRAME_ALIAS" in os.environ
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", FRAME):
    sys.exit(f"FRAME_ALIAS must be a plain host alias, not {FRAME!r}")
# Reuse one SSH connection for the frequent status/screenshot calls, where ssh
# supports it (not on Windows: there every command connects on its own).
# A private server (the MCP adapter starts one per session) keeps its own SSH masters, and
# uses the headsets without editing them.
PRIVATE = os.environ.get("FRAME_PRIVATE_SSH") == "1"
CONTROL = None if LOCAL else frame_host.control_path(private=PRIVATE)
# The ControlPath itself is per headset: the connector puts it in HOST_OPTS.
MUX = [str(LOCAL_WRAPPER) if LOCAL else "ssh", "-o", "BatchMode=yes"]
MUX_BASE = list(MUX)
# Commands use the master when it's up and connect directly when it isn't.
SSH_TAIL = [*(["-o", "ControlMaster=no"] if CONTROL else []), "-o", "ConnectTimeout=5"]
SSH = [*MUX, *SSH_TAIL]
# The address the connector picked (-o HostName=... and friends), in every ssh command.
HOST_OPTS = []

# Android helpers share the multiplexed connection when it's up.
frame_android.SSH_OPTS = SSH[1:]

# Pad delivery reserves the route before its own locks; InputAgent.start()
# captures that same route synchronously, so this lock must be reentrant.
_route_lock = threading.RLock()
_route_device_id = None  # the identity installed alongside FRAME and SSH, even when the alias is reused

# Long-lived ssh processes (ADB forwards, live video, input agents, file transfers)
# to terminate if the server stops mid-request.
_live_tunnels = set()

# Callbacks notified under `_route_lock` when `route()` switches to a different headset.
_route_hooks = []


def register_route_hook(fn):
    """Register a callback invoked when `route()` switches to a different headset."""
    if fn not in _route_hooks:
        _route_hooks.append(fn)


def route(alias, host_opts):
    """Point every ssh, scp and rsync at `alias` with `host_opts` (frame_link calls this
    when it picks a headset and an address). The lists change in place, so code holding
    them follows; frame_titles reads frame_android.SSH_OPTS at call time."""
    global _route_device_id
    with _get("_route_lock"):
        # Link holds its route lock and has already picked the destination. Don't
        # consult the registry here: a saved login may still be deferred.
        routed = getattr(_get("LINK"), "routed_device", None)
        device_id = routed["id"] if routed and routed.get("alias") == alias else None
        moved = alias != _get("FRAME") or device_id != _route_device_id
        if moved:
            power = _get_optional("_power")
            if power:
                power.stop('Headset switched; received samples retained for the previous headset')
            for hook in list(_get("_route_hooks")):
                hook()  # e.g. cancel queued input and both agents before publishing the new route
            _get("frame_catalog")._env.clear()  # the SteamOS and Lepton builds reports record are per headset
        _route_device_id = device_id
        _set("FRAME", alias)
        fa = _get("frame_android")
        fa.FRAME = alias
        opts = list(host_opts)
        _set("HOST_OPTS", opts)
        mux = _get("MUX")
        mux[:] = [*_get("MUX_BASE"), *opts]
        ssh_cmd = _get("SSH")
        ssh_cmd[:] = [*mux, *_get("SSH_TAIL")]
        fa.SSH_OPTS = ssh_cmd[1:]
    # Long-lived ssh processes started on the old route (outside the lock: they take their own).
    mv = _get_optional("macview")
    if mv:
        mv.retarget(alias, host_opts)  # its tunnel is its own ssh: it must follow the headset too


LINK = None  # the connector (frame_link.Link); None on the Frame itself

# Installs and other changes in progress. Switching headsets waits for them: they
# read the ssh settings step by step, so a switch could send the rest (or a failed
# install's clean-up) to the other headset.
_work_lock = threading.Lock()
_work = [0]
NOT_HEADSET_WORK = {"/api/steam-pipewire", "/api/devices", "/api/telemetry", "/api/telemetry/event", "/api/contact", "/api/contact/prompt", "/api/queue",
                    "/api/job/cancel", "/api/setup/discover", "/api/setup/pair-devkit"}


def _still_on(meant, read=False):
    """Refuses unless the app is on headset `meant`, if given. Call it with _work_lock held: a switch needs that too.
    Saving a headset that was only an ssh alias gives it a new id. Pages hear of that once running work has ended, and
    until then may still `read` it by its old id. A change waits for the new one: the saved address may be another."""
    link = _get("LINK")
    if link and meant:
        device = link.active_device()
        old = read and meant == f"alias-{device.get('alias')}"
        if (meant != device["id"] and not old) or not link.on_route(meant):
            raise Failure("Frame Control switched headsets; try again on this one", 409)


@contextlib.contextmanager
def working(meant=None, *, read=False):
    """Counts as running work. `meant`: the headset the page made this change for; if the
    app has switched away from it, refuse (checked together with counting, so a switch
    can't slip in between). A multi-step capture reserves the same work slot under read rules."""
    work_lock = _get("_work_lock")
    work = _get("_work")
    with work_lock:
        _still_on(meant, read=read)
        work[0] += 1
    try:
        yield
    finally:
        with work_lock:
            work[0] -= 1


@contextlib.contextmanager
def reading(meant=None):
    """For an answer the page then acts on: refused unless it comes from headset `meant`, the one the page shows, and
    the app stayed on it while it was read. It never holds up a switch."""
    link = _get("LINK")

    def route():
        with _get("_work_lock"):
            _still_on(meant, read=True)
            return link and link.gen
    before = route()
    yield
    if meant and route() != before:  # also there and back
        raise Failure("Frame Control switched headsets; try again on this one", 409)


def picture_device_id():
    """A saved alias may still have its old route. Call with a switch excluded."""
    link = _get("LINK")
    if link:
        with link.route_lock:
            if link.routed_device:
                return link.routed_device["id"]
    return agent_target()["id"]


def fixed_to_headset(meant=None):
    """For reading a picture, or a list one is chosen from: the headset the page shows (`meant`, refused if it's
    another), and what makes ssh() keep to it. Both are settled at one moment, so whatever comes back is that
    headset's, even after a switch. It never counts as work, not even for a moment, so it can't make a switch
    be refused, however slow the headset is."""
    with _get("_work_lock"):
        _still_on(meant, read=True)  # refuse at once, not after waiting for a connection to the other headset
        link = _get("LINK")
        first = link and "StrictHostKeyChecking=accept-new" in _get("SSH")
    if first:
        link.ensure(wait=0)  # let the connector establish the pin without waiting for first contact
    else:
        _get("ensure_master")()
    with _get("_work_lock"):
        _still_on(meant, read=True)
        link = _get("LINK")
        device_id = picture_device_id()
        # Copy both parts together. Address changes within a route also replace the SSH options.
        with _get("_route_lock"):
            return device_id, {"route": [*_get("SSH"), _get("FRAME")],
                               "route_gen": link.gen if link else None, "first_contact": False}


def busy_thread(fn, *args):
    """A thread that counts as work from before it starts until it ends."""
    work_lock = _get("_work_lock")
    work = _get("_work")
    with work_lock:
        work[0] += 1

    released = False

    def release():
        nonlocal released
        with work_lock:
            if not released:
                released = True
                work[0] -= 1

    def run():
        try:
            fn(*args)
        finally:
            release()
    try:
        worker = _get("threading").Thread(target=run, daemon=True)
    except Exception:
        release()
        raise
    start = worker.start

    def start_counted():
        try:
            start()
        except Exception:
            release()
            raise
    worker.start = start_counted
    return worker


def agent_target():
    """Stable identity and reviewable name for a human-approved agent action."""
    link = _get("LINK")
    local = _get("LOCAL")
    frame = _get("FRAME")
    device = link.active_device() if link else {"id": "local" if local else frame,
                                                "name": "This headset" if local else frame}
    return {"id": device["id"], "name": device["name"]}


class Failure(Exception):
    def __init__(self, message, status=502, apk=None, extra=None):
        super().__init__(message)
        self.status = status
        self.apk = apk
        self.extra = extra


class _CopyGuidance(Failure):
    """Expected copy outcome for the local job display. It may name the saved headset."""


# What ssh prints when it never reached the Frame, and what to tell the user
# instead. Only ssh's own wording is matched, so a command that ran on the Frame
# and failed keeps its real error.
UNREACHABLE = [
    (re.compile(r"Could not resolve hostname"),
     "Can't find the Frame on the network. Check it's on and connected, or run Set Up Connection."),
    (re.compile(r"port \d+: (Operation timed out|Connection timed out|Host is down|No route to host|"
                r"Network is unreachable)"),
     "The Frame isn't answering. It may be asleep, switched off, or on another network."),
    (re.compile(r"[Tt]imed out talking to "),
     "The Frame took too long to answer. It may be asleep or busy; try again."),
    (re.compile(r"port \d+: Connection refused"),
     "The Frame refused the connection. Check Developer Mode is still on."),
    (re.compile(r"Permission denied \(publickey"),
     "The Frame didn't accept this computer's SSH key. Set Up Connection pairs this computer with it "
     "again (Developer Mode must be on)."),
    # Before "Host key verification failed", which ssh prints after each of these.
    (re.compile(r"No \S+ host key is known for "),
     "The Frame's SSH identity isn't saved yet. Reconnecting saves it; or check and trust it on the Devices tab."),
    (re.compile(r"REMOTE HOST IDENTIFICATION HAS CHANGED|Host key verification failed"),
     "The Frame's SSH identity has changed: after SteamOS was reinstalled or reset, or a different device "
     "answering at its address. Check the new key on the Devices tab before trusting it."),
    (re.compile(r"kex_exchange_identification|Connection closed by .* port \d+|Connection reset by .* port \d+|"
                r"Connection to \S+ closed by remote host|client_loop: send disconnect:|"
                r"ssh_dispatch_run_fatal: Connection to \S+ port \d+: |"
                r"Received disconnect from \S+ port \d+:11: |"  # 11: by application, not an auth refusal
                r"close - IO is still pending on closed socket"),
     "The connection to the Frame dropped. Try again."),
]


def unreachable(message):
    """The plain-language reason the Frame couldn't be reached, or None if it was."""
    for pattern, friendly in _get("UNREACHABLE"):
        if pattern.search(message):
            return friendly
    return None


def error_body(message):
    """A JSON error body and status; SSH connection failures become one clear offline message."""
    friendly = _get("unreachable")(message)
    if friendly:
        return {"error": friendly, "offline": True, "detail": message}, 503
    return {"error": message}, None


# ---- Background jobs: installs that can outlast a request ------------------
#
# Flatpak and Android installs can take many minutes. The request starts the
# work and returns a job id at once; the page polls /api/job for the outcome.

JOB_TTL = 3600
_jobs_lock = threading.Lock()
_jobs = {}  # id -> {"label", "done", "error", "message", "result", "time"}


def _prune_jobs_locked():
    now = _get("time").time()
    jobs = _get("_jobs")
    ttl = _get("JOB_TTL")
    for j in [j for j, v in jobs.items() if v["done"] and now - v["time"] > ttl]:
        del jobs[j]


def _new_job_locked(label, job_id=None, **fields):
    _prune_jobs_locked()
    now = _get("time").time()
    job = job_id or secrets.token_hex(8)
    _get("_jobs")[job] = {"label": label, "done": False, "error": None, "message": None, "result": None, "time": now, **fields}
    return job


class JobCancelled(Exception):
    """Raised by a cancellable background job after stopping its work and cleaning up."""


class _CancelHandle:
    """Thread-safe cancellation signal and cleanup hooks for a background job."""

    def __init__(self, event, lock):
        self._event = event
        self._lock = lock
        self._hooks = []
        self._publishing = False

    def is_set(self):
        return self._event.is_set()

    def check(self):
        if self._event.is_set():
            raise JobCancelled()

    def wait(self, seconds):
        """Sleeps, unless the job is cancelled."""
        self._event.wait(seconds)
        self.check()

    def begin_publication(self):
        with self._lock:
            self.check()
            self._publishing = True

    def on_cancel(self, fn):
        """Register fn() to run when cancelled, or right away if already cancelled."""
        run_now = False
        with self._lock:
            if self._event.is_set():
                run_now = True
            else:
                self._hooks.append(fn)
        if run_now:
            try:
                fn()
            except Exception:
                pass
        return fn

    def clear_hook(self, fn):
        with self._lock:
            try:
                self._hooks.remove(fn)
            except ValueError:
                pass

    def trigger_locked(self):
        """Mark cancelled and pop cleanup hooks while self._lock is held."""
        if self._publishing:
            raise Failure("The Frame is finishing the copy. It can no longer be cancelled.", 409)
        self._event.set()
        hooks = list(self._hooks)
        self._hooks.clear()
        return hooks

    @staticmethod
    def run_hooks(hooks):
        for fn in hooks:
            try:
                fn()
            except Exception:
                pass

    def trigger(self):
        with self._lock:
            hooks = self.trigger_locked()
        self.run_hooks(hooks)


def _run_job(job, label, work, progress, cancel=None):
    jobs_lock = _get("_jobs_lock")
    jobs = _get("_jobs")

    def report(stage, percent=None, **extra):
        with jobs_lock:
            entry = jobs.get(job)
            if not entry or entry.get("done"):
                return
            entry.update(stage=stage, percent=percent, **extra)

    fields = {}
    try:
        if progress and cancel is not None:
            result = work(report, cancel)
        elif progress:
            result = work(report)
        elif cancel is not None:
            result = work(cancel)
        else:
            result = work()
        fields = {"message": result.get("message") or f"{label}: done", "result": result}
    except JobCancelled:
        fields = {"cancelled": True, "cancelling": False, "message": f"Cancelled {label}", "error": None}
    except (Failure, _get("frame_android").FrameError) as e:
        if cancel is not None and cancel.is_set():
            fields = {"cancelled": True, "cancelling": False, "message": f"Cancelled {label}", "error": None}
        elif isinstance(e, _CopyGuidance):
            fields = {"error": str(e)}
        else:
            fields = {"error": _get("unreachable")(str(e)) or str(e)}
            _get("frame_telemetry").diagnostic(f"job {label.split()[0]}", e)
    except SourceError as e:  # already user-readable, and about a store, not the Frame
        fields = {"error": str(e)}
    except Exception as e:
        if cancel is not None and cancel.is_set():
            fields = {"cancelled": True, "cancelling": False, "message": f"Cancelled {label}", "error": None}
        else:
            fields = {"error": f"{type(e).__name__}: {e}"}
            _get("frame_telemetry").diagnostic(f"job {label.split()[0]}", e)
    finally:
        with jobs_lock:
            jobs[job].update(fields, done=True, cancelling=False, time=_get("time").time())


def start_job(label, work, progress=False, *, cancellable=False, request_id=None, request=None, transfer=False):
    """Run work() in the background. It returns a dict with a "message"."""
    jobs_lock = _get("_jobs_lock")
    jobs = _get("_jobs")
    cancel = _CancelHandle(_get("threading").Event(), jobs_lock) if cancellable else None
    with jobs_lock:
        if request_id is not None:
            _prune_jobs_locked()
            existing = jobs.get(request_id)
            if existing:
                if existing.get('_request') != request:
                    raise Failure('This plugin request ID was already used for a different change', 409)
                return {"message": f"{label}…", "job": request_id}
        extra = {"_transfer": True} if transfer else {}
        if request_id is not None:
            extra['_request'] = request
        if cancellable:
            extra['cancellable'] = True
            extra['_cancel'] = cancel
        job = _new_job_locked(label, job_id=request_id, **extra)
    try:
        _get("busy_thread")(_get("_run_job"), job, label, work, progress, cancel).start()
    except Exception as error:
        # The panel reserves its request ID before POSTing. Retain a terminal
        # result for Check result instead of an unstarted job that runs forever.
        with jobs_lock:
            jobs[job].update(error=f'Could not start background job: {error}',
                             done=True, time=_get("time").time())
        raise
    reply = {"message": f"{label}…", "job": job}
    if cancellable:
        reply["cancellable"] = True
    return reply


def cancel_job(body):
    """POST /api/job/cancel {"job": id}: stop a running cancellable background job."""
    job_id = body.get("job")
    if not isinstance(job_id, str) or not job_id:
        raise Failure("missing job id", 400)
    hooks = []
    with _get("_jobs_lock"):
        entry = _get("_jobs").get(job_id)
        if not entry:
            raise Failure("no such job (the app may have restarted)", 404)
        if not entry.get("cancellable"):
            raise Failure("this job cannot be cancelled", 409)
        if entry.get("done"):
            if entry.get("cancelled"):
                return {"message": entry.get("message") or f"Cancelled {entry['label']}", "cancelled": True}
            raise Failure("this job has already finished", 409)
        handle = entry.get("_cancel")
        if handle:
            hooks = handle.trigger_locked()
        entry["cancelling"] = True
        label = entry["label"]
    if hooks:
        _CancelHandle.run_hooks(hooks)
    return {"message": f"Cancelling {label}…", "cancelled": True}


# ---- The install queue: Android games and apps, one after another ----------
#
# Installs from the Android store, Import from my Quest and My Meta library each copy
# a game into a Lepton instance, and each refuses to start while another is running.
# Queued, the page can line up several: one worker runs them in order, each as a
# normal job (/api/job) that reads "queued" until its turn. A queued install can be
# removed until it starts; each runs on the headset it was queued for, or not at all.

_queue = []  # [job, label, work, progress, headset id], in order; the running one is not here
_queue_state = {"worker": False, "running": None}


def _restage_locked():
    q = _get("_queue")
    qs = _get("_queue_state")
    jobs = _get("_jobs")
    ahead = 1 if qs["running"] else 0
    for i, (job, *_) in enumerate(q):
        n = ahead + i
        jobs[job]["stage"] = f"Queued: {n} install{'' if n == 1 else 's'} before it" if n else "Queued: next"


def queue_job(label, work, progress=False):
    """Like start_job, but runs after every install queued before it."""
    link = _get("LINK")
    device = link.active_device()["id"] if link else None
    jobs_lock = _get("_jobs_lock")
    jobs = _get("_jobs")
    q = _get("_queue")
    qs = _get("_queue_state")
    with jobs_lock:
        job = _new_job_locked(label, queued=True, stage=None, percent=None)
        q.append([job, label, work, progress, device])
        _restage_locked()
        ahead = len(q) - 1 + (1 if qs["running"] else 0)
        start, qs["worker"] = not qs["worker"], True
    if start:
        try:
            _get("threading").Thread(target=_get("_drain_queue"), daemon=True).start()
        except Exception as error:
            with jobs_lock:
                q[:] = [item for item in q if item[0] != job]
                jobs[job].update(error=f"Could not start install queue worker: {error}",
                                 queued=False, stage=None, done=True, time=_get("time").time())
                if not q and not qs["running"]:
                    qs["worker"] = False
                _restage_locked()
            raise
    return {"message": f"{label}: queued, {ahead} before it" if ahead else f"{label}…", "job": job, "queued": ahead}


def _drain_queue():
    while True:
        jobs_lock = _get("_jobs_lock")
        jobs = _get("_jobs")
        q = _get("_queue")
        qs = _get("_queue_state")
        with jobs_lock:
            if not q:
                qs.update(worker=False, running=None)
                return
            job, label, work, progress, device = q.pop(0)
            qs["running"] = job
            jobs[job].update(queued=False, stage=None)
            _restage_locked()

        def guarded(*report, work=work, device=device):
            with _get("working")(device):  # refused if the app switched headsets since it was queued
                return work(*report)
        _get("_run_job")(job, label, guarded, progress)


def install_queue():
    """The running install and those waiting, in order."""
    with _get("_jobs_lock"):
        qs = _get("_queue_state")
        q = _get("_queue")
        jobs = _get("_jobs")
        ids = ([qs["running"]] if qs["running"] else []) + [item[0] for item in q]
        return {"jobs": [{"job": j, "label": jobs[j]["label"], "queued": bool(jobs[j].get("queued")),
                          "stage": jobs[j].get("stage"), "percent": jobs[j].get("percent")}
                         for j in ids if j in jobs]}


def queue_action(body):
    """{"action": "remove", "job"}: take a waiting install out of the queue."""
    if body.get("action") != "remove":
        raise Failure("unknown action", 400)
    job = body.get("job")
    with _get("_jobs_lock"):
        q = _get("_queue")
        jobs = _get("_jobs")
        for i, item in enumerate(q):
            if item[0] == job:
                del q[i]
                jobs[job].update(done=True, queued=False, cancelled=True, stage=None, time=_get("time").time(),
                                 error="Removed from the install queue")
                _restage_locked()
                return {"message": f"Removed {jobs[job]['label']} from the install queue"}
    raise Failure("that install isn't waiting in the queue (it may have started or finished)", 409)


def active_transfers():
    """A reloaded desktop page can follow and cancel copies without starting them again."""
    with _get("_jobs_lock"):
        return {"jobs": [{"job": key, "label": job["label"], "cancellable": job["cancellable"]}
                         for key, job in _get("_jobs").items() if job.get("_transfer") and not job["done"]]}


def job_status(query):
    with _get("_jobs_lock"):
        job = _get("_jobs").get((parse_qs(query).get("id") or [""])[0])
        snapshot = job and {k: v for k, v in job.items() if k != "time" and not k.startswith("_")}
    if not snapshot:
        raise Failure("no such job (the app may have restarted)", 404)
    return snapshot


# ---- SSH transport, retry, and Windows ACL repair --------------------------

def ensure_master():
    """Make sure the connection to the headset is up, or being tried (frame_link.Link.ensure)."""
    link = _get("LINK")
    if link:
        link.ensure()


def openssh_failure(tool, result, text=True):
    """A failed ssh/scp result, preserving whether OpenSSH itself lost the link."""
    def output(value):
        return (value or "") if text else (value or b"").decode(errors="replace")

    fh = _get("frame_host")
    strip = _get("strip_ansi")
    stderr, stdout = output(result.stderr), output(result.stdout)
    fallback = (fh.ssh_exit_message(result.returncode) if tool == "ssh"
                else f"{tool} exited {result.returncode}")
    failure = Failure(strip(stderr or stdout).strip() or fallback)
    failure.stdout = stdout
    failure.had_output = bool(stdout)
    if fh.ssh_link_failed(result.returncode, strip(stderr), stdout):
        fh.link_failure(failure)
    return failure


_WINDOWS_SSH_DROPPED = re.compile(r"^(?:client_loop: send disconnect:|"
                                  r"close - IO is still pending on closed socket\.)", re.M)

# Only in combination with a Windows drop. A companion line alone never
# authorizes a retry, and authentication or remote errors must still surface.
_WINDOWS_DROP_COMPANION = re.compile(
    r"Connection to \S+ closed by remote host\.|Connection (?:closed|reset) by \S+ port \d+|"
    r"ssh_dispatch_run_fatal: Connection to \S+ port \d+: Connection aborted|"
    r"Received disconnect from \S+ port \d+:11: Disconnected by application|Disconnected from \S+ port \d+")


def _retryable_windows_ssh(result):
    """Whether Windows OpenSSH lost the connection, rather than the remote command failing."""
    if not _get("frame_host").WINDOWS or result.returncode == 0:
        return False
    text = result.stderr or result.stdout or ""
    if isinstance(text, bytes):
        text = text.decode(errors="replace")
    return bool(_WINDOWS_SSH_DROPPED.search(_get("strip_ansi")(text)))


def _checked_command(command, lifetime, *, first_contact=False, session=False, copy_target=None):
    link = _get("LINK")
    if not link:
        if copy_target:
            raise _CopyGuidance(_VERIFY_COPY, 409)
        return command
    expected = (copy_target.device_id, copy_target.pins) if copy_target else None
    try:
        argv = frame_link.checked_ssh(link.reg, command, lifetime, first_contact=first_contact,
                                      session=session, expected=expected)
    except frame_devices.DeviceError as exc:
        if copy_target and isinstance(exc, frame_link.MissingPin):
            raise _CopyGuidance(_VERIFY_COPY, 409) from exc
        raise Failure(str(exc)) from exc
    if copy_target and (link is not _get("LINK") or (link.routed_device or {}).get("id") != copy_target.device_id):
        raise _CopyGuidance(_VERIFY_COPY, 409)
    return argv


@contextlib.contextmanager
def helper_route(*, script=False):
    """Read the alias and options together, then release the route lock before reading the key."""
    with _get("_route_lock"):
        if script:
            alias, command = _get("FRAME"), list(_get("SSH"))
        else:
            android = _get("frame_android")
            alias, command = android.FRAME, ["ssh", *android.SSH_OPTS]
    with contextlib.ExitStack() as lifetime:
        yield alias, _checked_command(command, lifetime)[1:]


frame_android.ssh_route = helper_route


def _run_checked_ssh(command, *, copy_target=None, before_send=None, first_contact=True, **kwargs):
    with contextlib.ExitStack() as lifetime:
        argv = _checked_command(command, lifetime, first_contact=first_contact, copy_target=copy_target)
        if before_send:
            before_send()
        return _get("frame_host").run_ssh(argv, **kwargs)


def open_channel(command, *, rsync=None, copy_source=None, cancel=None, **kwargs):
    """Keep the checked key available after Popen, until the channel owner releases it."""
    with contextlib.ExitStack() as lifetime:
        argv = _checked_command(command, lifetime, copy_target=copy_source.target if copy_source else None)
        if rsync is not None:
            argv = [*rsync[0], "-e", shlex.join(argv), *rsync[1]]
        # The selected file or its path may have changed while we waited for the registry lock.
        if copy_source:
            copy_source.check()
        if cancel:
            cancel.check()
        proc = _get("subprocess").Popen(argv, **kwargs)
        proc._frame_ssh_files = lifetime.pop_all()
        return proc


def release_channel(proc):
    _get("_live_tunnels").discard(proc)
    proc._frame_ssh_files.close()


def _run_retryable_ssh(command, **kwargs):
    """Retry one Windows connection drop. Only use for operations safe to restart.
    command() builds the argv from the current route, so the retry follows a new address
    the connector picked; it is never retried on a different headset."""
    link = _get("LINK")
    route_gen = link.gen if link else None
    alias = _get("FRAME")
    result = _run_checked_ssh(command(), **kwargs)
    if not _get("_retryable_windows_ssh")(result):
        return result
    if link:
        error = result.stderr or result.stdout or "The connection dropped"
        if isinstance(error, bytes):
            error = error.decode(errors="replace")
        link.lost(_get("strip_ansi")(error), route_gen)
        _get("ensure_master")()
    if _get("FRAME") != alias:
        return result  # switched headsets meanwhile: the first failure stands
    return _run_checked_ssh(command(), **kwargs)


def ssh(remote, *, stdin=None, timeout=30, text=True, route=None, route_gen=None, retry=False,
        before_send=None, copy_target=None, first_contact=True):
    # Long-lived helper delivery/cleanup owns an immutable command prefix. It
    # must not reconnect through the currently selected headset after a switch.
    # `route_gen`: which of the connector's routes that prefix was, so it can be told if it broke.
    fh = _get("frame_host")
    sub = _get("subprocess")
    link = _get("LINK")
    if route is None:
        route_gen = link.gen if link else None
    alias = route[-1] if route is not None else _get("FRAME")
    try:
        if route is None:
            _get("ensure_master")()
        # Never let ssh inherit our stdin: under the app it's the pipe held open for
        # --exit-on-eof, and Windows' ssh.exe waits on it forever.
        feed = {"input": stdin} if stdin is not None else {"stdin": sub.DEVNULL}
        run = dict(first_contact=first_contact, capture_output=True, **feed, text=text, encoding="utf-8" if text else None,
                   errors="replace" if text else None, timeout=timeout)
        if copy_target:
            run["copy_target"] = copy_target
        if before_send:
            run["before_send"] = before_send
        if retry and route is None and before_send is None:
            r = _get("_run_retryable_ssh")(lambda: [*_get("SSH"), _get("FRAME"), remote], **run)
        else:
            r = _run_checked_ssh([*(route if route is not None else [*_get("SSH"), _get("FRAME")]), remote], **run)
    except sub.TimeoutExpired:
        raise fh.link_failure(Failure(f"Timed out talking to {alias}"))
    except OSError as error:
        if LOCAL:
            raise Failure("Could not run the local headset controls. Check the installed app.") from error
        raise
    if r.returncode != 0:
        err = (r.stderr or r.stdout) if text else (r.stderr or r.stdout).decode(errors="replace")
        if r.returncode == 255 and not before_send and _get("repair_ssh_config")(err):
            return _get("ssh")(remote, stdin=stdin, timeout=timeout, text=text, route=route, route_gen=route_gen,
                               retry=retry, copy_target=copy_target, first_contact=first_contact)
        stderr = (r.stderr if text else (r.stderr or b"").decode(errors="replace")) or ""
        stdout = (r.stdout if text else (r.stdout or b"").decode(errors="replace")) or ""
        if fh.ssh_failed_exit(r.returncode) and link and route_gen is not None and (
                _get("unreachable")(err) or fh.ssh_link_failed(r.returncode, _get("strip_ansi")(stderr), stdout)):
            link.lost(err, route_gen)  # ssh itself failed: the connector reconnects
        raise _get("openssh_failure")("ssh", r, text)
    return r.stdout


_config_repaired = False


def repair_ssh_config(err):
    """Windows' OpenSSH refused ~/.ssh/config for its ACL: give the file a private one,
    once per run. -> True if it did, so the command is worth retrying."""
    fh = _get("frame_host")
    fd = _get("frame_devices")
    if _get("_config_repaired") or not fh.WINDOWS or fh.BAD_PERMISSIONS not in err:
        return False
    # ssh doubles the backslashes: "C:\\Users\\me/.ssh/config"
    named = re.sub(r"[\\/]+", "/", err.split(fh.BAD_PERMISSIONS, 1)[1].splitlines()[0].strip())
    config = fd.ssh_config()
    if not named.lower().endswith("/" + config.name.lower()):
        return False  # a key or another file: not ours to rewrite
    _set("_config_repaired", True)
    try:
        if fd.repair_permissions(config):
            print(f"Gave {config} a private ACL: ssh refused it ({named})", file=sys.stderr)
            return True
    except OSError as e:
        print(f"Couldn't repair {config}'s permissions: {e}", file=sys.stderr)
    return False


def strip_ansi(s):
    return re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|\r", "", s)


def terminal(argv):
    """Open a terminal window running argv (for anything needing a password)."""
    fh = _get("frame_host")
    try:
        return fh.open_terminal(argv)
    except fh.MissingTool as e:
        raise Failure(str(e), 400)
    except fh.HostError as e:
        raise Failure(str(e), 500)


# ---- Headsets and device route helpers -------------------------------------

def open_session(command):
    # A saved headset's session runs through a Python helper. Check the client before wrapping it.
    if not _get("frame_host").which(command[0]):
        raise Failure(f"Can't find {command[0]}. Install the OpenSSH client and try again.", 400)
    with contextlib.ExitStack() as lifetime:
        argv = _checked_command(command, lifetime, session=True)
        where = _get("terminal")(argv)
        lifetime.pop_all()  # the terminal child now owns the snapshot
        return where


def open_setup(alias, host=None):
    """Set Up Connection for `alias` in a terminal window, as the app's menu does."""
    argv = [sys.executable, "-I", "-u", "-B", "-X", "utf8", str(_get("HERE") / "frame_connect.py"), "--alias", alias]
    if os.environ.get("FRAME_USER"):  # a new terminal window may not get our environment
        argv += ["--user", os.environ["FRAME_USER"]]
    return _get("terminal")(argv + ([host] if host else []))


def devices_post(body):
    link = _get("LINK")
    if not link:
        raise Failure("Headsets are managed from the computer app", 400)
    if _get("PRIVATE"):
        raise Failure("Headsets are managed in the Frame Control app", 403)
    fd = _get("frame_devices")
    fl = _get("frame_link")
    work = _get("_work")
    try:
        # Under the work lock: nothing can start on the old headset while it switches. Reading a headset's key changes
        # nothing and may take long, so nothing waits for that.
        reads = isinstance(body, dict) and body.get("action") == "identity-scan"
        with contextlib.nullcontext() if reads else _get("_work_lock"):
            return fl.devices_action(link, body, _get("open_setup"), lambda: work[0])
    except fd.DeviceError as e:
        raise Failure(str(e), 400)


def devices_get(path, query):
    link = _get("LINK")
    if not link:
        raise Failure("Headsets are managed from the computer app", 400)
    q = parse_qs(query)
    device = (q.get("id") or [None])[0]
    fd = _get("frame_devices")
    fl = _get("frame_link")
    try:
        if path == "/api/devices":
            return dict(fl.devices_view(link), nextAlias=fl.next_alias(link))
        if path == "/api/devices/tailscale":
            return fl.tailscale_find(link, device)
        return fl.mdns_find(link, device)
    except fd.DeviceError as e:
        raise Failure(str(e), 400)


def connection_state():
    link = _get("LINK")
    if not link:  # on the Frame itself there's nothing to find
        return {"local": True, "phase": "connected", "version": 0}
    return link.snapshot()


def connection_route():
    if _get("LOCAL"):
        raise Failure("The OBS headset source runs on a computer, not on the headset", 400)
    link = _get("LINK")
    if link and link.thread and link.thread.is_alive():
        link.ensure(wait=5)
    if link:
        alias, opts = link.ssh_route()  # releases its route lock before reconciling saved keys
    else:
        with _get("_route_lock"):
            alias, opts = _get("FRAME"), list(_get("HOST_OPTS"))
    try:
        return _get("frame_link").safe_ssh_route(alias, opts)
    except ValueError as e:
        raise Failure(str(e), 400) from e


# ---- Pipe streaming & large file transfers ---------------------------------

def fetch_file(remote, local):
    """Copy one file from the Frame (a path relative to its home) to `local`."""
    _get("ensure_master")()
    sub = _get("subprocess")
    try:
        # Modern scp uses SFTP, so the remote path isn't parsed by a shell. -p keeps its time.
        r = _run_checked_ssh(
            ["scp", "-p", *_get("SSH")[1:], f"{_get('FRAME')}:{remote}", str(local)],
            capture_output=True, stdin=sub.DEVNULL, text=True, encoding="utf-8", errors="replace", timeout=3600,
        )
    except sub.TimeoutExpired:
        raise Failure(f"Copying {Path(remote).name} timed out")
    if r.returncode != 0:
        raise _get("openssh_failure")("scp", r)


def _pipe_reader(pipe):
    """Chunks from a pipe via a thread; select() can't wait on pipes on Windows."""
    chunks = queue.Queue()  # unbounded: the pump never blocks, so it ends at EOF

    def pump():
        try:
            while True:
                chunk = pipe.read1(1 << 16) if hasattr(pipe, "read1") else os.read(pipe.fileno(), 1 << 16)
                chunks.put(chunk)
                if not chunk:
                    return
        except (OSError, ValueError):
            chunks.put(b"")

    _get("threading").Thread(target=pump, daemon=True).start()
    return chunks


def _next_chunk(chunks, timeout):
    """The next chunk, b"" at end of stream, or None after `timeout` seconds of silence."""
    try:
        return chunks.get(timeout=timeout)
    except queue.Empty:
        return None


# rsync 3.5 prints a byte unit even with --no-human-readable ("16384B 100%").
_RSYNC_PROGRESS = re.compile(r"^\s*([0-9][0-9,._]*)B?\s+(\d{1,3})%(?:\s+(\S+))?")
_rsync_progress2_cache = {}
_PUSH_STREAM_CHUNK = 256 * 1024


def _human_bytes(n):
    value = float(max(0, n))
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{int(n)} B"


def _push_timeout(total_bytes):
    # A large file can legitimately take more than an hour over Wi-Fi. Keep a
    # finite deadline, but allow roughly one MiB/s plus startup time.
    return max(3600, min(24 * 3600, int(total_bytes / (1 << 20)) + 600))


def _rsync_supports_progress2(rsync_exe):
    cache = _get("_rsync_progress2_cache")
    cached = cache.get(rsync_exe)
    if cached is not None:
        return cached
    sub = _get("subprocess")
    try:
        r = sub.run([rsync_exe, "--info=help"], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", stdin=sub.DEVNULL, timeout=5)
        supported = r.returncode == 0 and "PROGRESS" in (r.stdout or "").upper()
    except (OSError, sub.TimeoutExpired):
        supported = False
    cache[rsync_exe] = supported
    return supported


_STOP_KILL_GRACE = 2.0


def _force_kill_if_alive(proc):
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass


def _stop_proc(proc):
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
    if proc.poll() is None:
        timer = _get("threading").Timer(_get("_STOP_KILL_GRACE"), _force_kill_if_alive, args=(proc,))
        timer.daemon = True
        timer.start()
        return timer
    return None


def _kill_proc(proc):
    sub = _get("subprocess")
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
    if proc.poll() is None:
        try:
            proc.wait(timeout=2)
        except (sub.TimeoutExpired, OSError):
            _force_kill_if_alive(proc)
            try:
                proc.wait(timeout=5)
            except (sub.TimeoutExpired, OSError):
                pass


def _cleanup_remote_part(remote_part_q, *, route=None, source=None, for_retry=False):
    try:
        _get("ssh")(f"rm -f -- {remote_part_q}", timeout=15, route=route,
                    copy_target=source.target if source else None)
        return True
    except _CopyGuidance:
        if for_retry:
            raise  # stop the retry and tell the user why, without reporting a disconnect
        return False
    except Exception:
        return False


def _progress_emitter(report, name, total_bytes):
    last_time = [0.0]
    last_pct = [-1.0]

    def emit(sent, pct, *, force=False):
        if report is None:
            return
        now = _get("time").monotonic()
        sent = max(0, min(int(sent), total_bytes)) if total_bytes > 0 else max(0, int(sent))
        pct = max(0.0, min(100.0, float(pct)))
        if not force and now - last_time[0] < 0.2 and abs(pct - last_pct[0]) < 0.5:
            return
        last_time[0] = now
        last_pct[0] = pct
        stage = (f"Copied {name}" if force and pct >= 100.0
                 else f"Copying {name} ({_human_bytes(sent)} / {_human_bytes(total_bytes)})")
        report(stage, round(pct, 1), bytes_sent=sent, bytes_total=total_bytes)

    return emit


_PUBLISH_COPY = '''
import itertools, os, sys
part, requested, policy = sys.argv[1:]
folder, name = os.path.split(requested)
if policy == 'replace':
    os.replace(part, requested)
    print(name)
    sys.exit(0)
stem, extension = os.path.splitext(name)
limit = os.pathconf(folder, 'PC_NAME_MAX')
for number in itertools.count():
    candidate = name
    if number:
        suffix = f' ({number})'
        room = limit - len(suffix) - len(os.fsencode(extension))
        if room < 1:
            stem, extension = name, ''
            room = limit - len(suffix)
        candidate = os.fsencode(stem)[:room].decode('utf-8', 'ignore') + suffix + extension
    try:
        os.link(part, os.path.join(folder, candidate))
    except FileExistsError:
        continue
    os.unlink(part)
    print(candidate)
    break
'''


def _publish_copy(remote_part_q, dest_dir, name, total_bytes, replace, cancel, emit, source=None, *, route=None):
    remote_final = f"{dest_dir}/{name}" if dest_dir else name
    remote_final_q = f'"$HOME"/{shlex.quote(remote_final)}'
    policy = "replace" if replace else "keep"

    def before_save():
        if source:
            source.check()
        if cancel:
            cancel.begin_publication()

    try:
        if cancel:
            cancel.check()
        if source:
            source.check()  # after reading, then again after ssh waits for a connection
        output = _get("ssh")(
            f"test -f {remote_part_q} && ! test -L {remote_part_q} "
            f"&& test \"$(wc -c < {remote_part_q})\" -eq {total_bytes} "
            f"|| {{ echo \"Incomplete copy: size mismatch\" >&2; exit 1; }}; "
            f"python3 -c {shlex.quote(_PUBLISH_COPY)} {remote_part_q} {remote_final_q} {policy}", timeout=60,
            route=route, before_send=before_save, copy_target=source.target if source else None)
    except BaseException:
        _get("_cleanup_remote_part")(remote_part_q, route=route, source=source)
        raise
    actual = output.removesuffix("\n")
    if not actual or "/" in actual or "\n" in actual:
        raise Failure("The Frame did not confirm the saved filename")
    emit(total_bytes, 100, force=True)
    return f"Sent to ~/Downloads/{actual}" if dest_dir == "Downloads" else f"Sent {actual} to ~/{dest_dir}/"


def _copy_timeout(name, source):
    return Failure("Copying the selected file timed out" if source else f"Copying {name} timed out")


def _push_file_rsync(path, name, dest_dir, total_bytes, timeout, emit, cancel, replace, *, source=None):
    sub = _get("subprocess")
    tm = _get("time")
    tunnels = _get("_live_tunnels")
    nonce = secrets.token_hex(6)
    # Pure ASCII temp name avoids both NAME_MAX overflow on long filenames and
    # rsync --secluded-args vs remote-shell quoting differences.
    remote_part = f"{dest_dir}/.frame-transfer-{nonce}.part" if dest_dir else f".frame-transfer-{nonce}.part"
    remote_part_q = f'"$HOME"/{shlex.quote(remote_part)}'
    argv = ["rsync", "-aL", "--inplace", "--no-human-readable", "--info=progress2"]
    with _get("_route_lock"):
        command = list(_get("SSH"))
        paths = [str(path), f"{_get('FRAME')}:{remote_part}"]
    deadline = tm.monotonic() + timeout
    errors = _get("tempfile").TemporaryFile()
    proc = None
    stop_hook = None
    try:
        inherit = {"pass_fds": (source.fd,)} if source else {}
        proc = open_channel(command, rsync=(argv, paths), stdin=sub.DEVNULL, stdout=sub.PIPE,
                            stderr=errors, copy_source=source, cancel=cancel, **inherit)
        tunnels.add(proc)
        if cancel:
            stop_hook = cancel.on_cancel(lambda p=proc: _get("_stop_proc")(p))
        emit(0, 0, force=True)
        chunks = _pipe_reader(proc.stdout)
        had_output = False
        buf = ""
        while True:
            if cancel and cancel.is_set():
                _get("_kill_proc")(proc)
                _get("_cleanup_remote_part")(remote_part_q, source=source)
                raise JobCancelled()
            if tm.monotonic() > deadline:
                _get("_kill_proc")(proc)
                _get("_cleanup_remote_part")(remote_part_q, source=source)
                raise _copy_timeout(name, source)
            try:
                chunk = chunks.get(timeout=0.25)
            except queue.Empty:
                # rsync can exit before the reader queues its last progress
                # update. Only the reader's EOF means we've drained the pipe.
                continue
            if not chunk:
                break
            had_output = True
            buf += chunk.decode("utf-8", errors="replace")
            parts = re.split(r"[\r\n]+", buf)
            buf = parts.pop()
            for segment in parts:
                m = _RSYNC_PROGRESS.match(segment)
                if m:
                    sent = int(re.sub(r"[,._]", "", m.group(1)))
                    pct = min(99.9, float(int(m.group(2))))
                    emit(sent, pct)
        if buf:
            m = _RSYNC_PROGRESS.match(buf)
            if m:
                sent = int(re.sub(r"[,._]", "", m.group(1)))
                pct = min(99.9, float(int(m.group(2))))
                emit(sent, pct)
        while proc.poll() is None:
            if cancel and cancel.is_set():
                _get("_kill_proc")(proc)
                _get("_cleanup_remote_part")(remote_part_q, source=source)
                raise JobCancelled()
            remaining = deadline - tm.monotonic()
            if remaining <= 0:
                _get("_kill_proc")(proc)
                _get("_cleanup_remote_part")(remote_part_q, source=source)
                raise _copy_timeout(name, source)
            try:
                proc.wait(timeout=min(0.25, remaining))
            except sub.TimeoutExpired:
                continue
        errors.seek(0)
        stderr_text = errors.read().decode("utf-8", errors="replace")
        if cancel and cancel.is_set():
            _get("_cleanup_remote_part")(remote_part_q, source=source)
            raise JobCancelled()
        if proc.returncode != 0:
            _get("_cleanup_remote_part")(remote_part_q, source=source)
            failure = _get("openssh_failure")("rsync", sub.CompletedProcess(argv, proc.returncode, "", stderr_text))
            failure.had_output = had_output  # progress was streamed, not collected in stdout
            raise failure
    finally:
        if stop_hook is not None and cancel is not None:
            cancel.clear_hook(stop_hook)
        if proc is not None:
            if proc.poll() is None:
                _get("_kill_proc")(proc)
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except OSError:
                    pass
            release_channel(proc)
        try:
            errors.close()
        except OSError:
            pass
    return _publish_copy(remote_part_q, dest_dir, name, total_bytes, replace, cancel, emit, source)


def _push_file_ssh_stream(path, name, dest_dir, total_bytes, timeout, emit, cancel, replace, *,
                          selected=None, target=None):
    sub = _get("subprocess")
    tm = _get("time")
    th = _get("threading")
    tunnels = _get("_live_tunnels")
    dest_dir_q = f'"$HOME"/{shlex.quote(dest_dir)}' if dest_dir else '"$HOME"'
    with _get("_route_lock"):
        alias = _get("FRAME")
        link = _get("LINK")
        route_gen = link.gen if link else None

    def stream_route():
        # A reconnect may pick another address for the same headset.
        with _get("_route_lock"):
            if _get("FRAME") != alias or _get("LINK") is not link or (link and link.gen != route_gen):
                raise _CopyGuidance("The headset changed. Choose the file again.", 409)
            return [*_get("SSH"), alias]

    for attempt in range(2):
        if cancel:
            cancel.check()
        nonce = secrets.token_hex(6)
        remote_part = f"{dest_dir}/.frame-transfer-{nonce}.part" if dest_dir else f".frame-transfer-{nonce}.part"
        remote_part_q = f'"$HOME"/{shlex.quote(remote_part)}'
        # Verify exact byte count before atomic rename so a dropped or cancelled stream
        # never publishes a truncated file at the final path.
        remote_cmd = (
            f"set -eu; mkdir -p -- {dest_dir_q}; "
            f"part={remote_part_q}; "
            f"trap 'rm -f -- \"$part\"' EXIT; "
            f"trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM; "
            f"cat > \"$part\"; "
            f"test \"$(wc -c < \"$part\")\" -eq {total_bytes} "
            f"|| {{ echo \"Incomplete copy: size mismatch\" >&2; exit 1; }}; "
            f"trap - EXIT"
        )
        argv = [*stream_route(), remote_cmd]

        def cleanup():
            _get("_cleanup_remote_part")(remote_part_q, route=stream_route() if attempt else None, source=source)

        deadline = tm.monotonic() + timeout
        src, source = _open_source(path, selected, target)
        errors = _get("tempfile").TemporaryFile()
        proc = None
        stop_hook = None
        deadline_timer = None
        timed_out = th.Event()
        try:
            proc = open_channel(argv, stdin=sub.PIPE, stdout=sub.DEVNULL, stderr=errors,
                                copy_source=source, cancel=cancel)
            tunnels.add(proc)
            if cancel:
                stop_hook = cancel.on_cancel(lambda p=proc: _get("_stop_proc")(p))

            def _on_timeout(p=proc, flag=timed_out):
                flag.set()
                _get("_kill_proc")(p)

            deadline_timer = th.Timer(timeout, _on_timeout)
            deadline_timer.daemon = True
            deadline_timer.start()
            emit(0, 0, force=True)
            sent = 0
            chunk_size = _get("_PUSH_STREAM_CHUNK")
            while True:
                if cancel and cancel.is_set():
                    _get("_kill_proc")(proc)
                    cleanup()
                    raise JobCancelled()
                if timed_out.is_set() or tm.monotonic() > deadline:
                    _get("_kill_proc")(proc)
                    cleanup()
                    raise _copy_timeout(name, source)
                try:
                    chunk = src.read(chunk_size)
                except OSError as error:
                    if source is None:
                        raise
                    raise _source_failure(error) from None
                if not chunk:
                    break
                try:
                    proc.stdin.write(chunk)
                except (BrokenPipeError, OSError):
                    break
                sent += len(chunk)
                pct = min(99.9, round(100.0 * sent / total_bytes, 1)) if total_bytes > 0 else 99.9
                emit(sent, pct)
            if cancel and cancel.is_set():
                _get("_kill_proc")(proc)
                cleanup()
                raise JobCancelled()
            if timed_out.is_set() or tm.monotonic() > deadline:
                _get("_kill_proc")(proc)
                cleanup()
                raise _copy_timeout(name, source)
            try:
                proc.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            while proc.poll() is None:
                if cancel and cancel.is_set():
                    _get("_kill_proc")(proc)
                    if proc.returncode == 0:
                        break
                    cleanup()
                    raise JobCancelled()
                remaining = deadline - tm.monotonic()
                if timed_out.is_set() or remaining <= 0:
                    _get("_kill_proc")(proc)
                    if proc.returncode == 0:
                        break
                    cleanup()
                    raise _copy_timeout(name, source)
                try:
                    proc.wait(timeout=min(0.25, remaining))
                except sub.TimeoutExpired:
                    continue
            errors.seek(0)
            stderr_text = errors.read().decode("utf-8", errors="replace")
            if proc.returncode == 0:
                if attempt:
                    _get("ensure_master")()  # check the target after waiting, then pin the save to it
                return _publish_copy(remote_part_q, dest_dir, name, total_bytes, replace, cancel, emit, source,
                                     route=stream_route() if attempt else None)
            if cancel and cancel.is_set():
                cleanup()
                raise JobCancelled()
            if timed_out.is_set():
                cleanup()
                raise _copy_timeout(name, source)
            result = sub.CompletedProcess(argv, proc.returncode, "", stderr_text)
            failure = _get("openssh_failure")("ssh", result)
            if _get("_retryable_windows_ssh")(result):
                # The receiver may have finished and disarmed its cleanup trap.
                # Only the temporary stream can restart, never the final save.
                error = _get("strip_ansi")(stderr_text)
                if link:
                    link.lost(error, route_gen)
                    _get("ensure_master")()
                # Don't hide a remote error behind a disconnect or a failed cleanup.
                other = [line for line in error.splitlines() if line.strip()
                         and not _WINDOWS_SSH_DROPPED.match(line) and not _WINDOWS_DROP_COMPANION.fullmatch(line)]
                if target and not other:
                    target.check()
                cleaned = _get("_cleanup_remote_part")(remote_part_q, route=stream_route(), source=source,
                                                       for_retry=not other)
                if other:
                    # Preserve SSH's session limit for refusals, without making
                    # a failed session eligible for another connection attempt.
                    detail = Failure("\n".join(other))
                    if all(_get("frame_host").ssh_link_failed(proc.returncode, line) for line in other):
                        raise detail from failure
                    raise detail
                # A desktop selection needs the connector to confirm the target.
                if attempt == 0 and cleaned and (link or selected is None):
                    continue
                # Windows can exit 1 for a disconnect. With no remote error,
                # count it once per session like the other SSH failures.
                _get("frame_host").link_failure(failure)
            elif not getattr(failure, "frame_link_failed", False):
                cleanup()
            raise failure
        finally:
            if deadline_timer is not None:
                deadline_timer.cancel()
            if stop_hook is not None and cancel is not None:
                cancel.clear_hook(stop_hook)
            try:
                src.close()
            except OSError:
                pass
            if proc is not None:
                if proc.poll() is None:
                    _get("_kill_proc")(proc)
                if proc.stdin is not None:
                    try:
                        proc.stdin.close()
                    except OSError:
                        pass
                release_channel(proc)
            try:
                errors.close()
            except OSError:
                pass


_VERIFY_COPY = "Check the headset's SSH key on the Devices tab, then choose the file again."


@dataclass(frozen=True)
class _CopyTarget:
    device_id: str
    pins: tuple

    def check(self):
        if not self.pins or self != _copy_target(_get("LINK")):
            raise _CopyGuidance(_VERIFY_COPY, 409)

    def tag(self):
        # Bind queued files to the selection without returning key details to the page.
        return "|" + hashlib.sha256(repr((self.device_id, self.pins)).encode()).hexdigest()


def _copy_target(link):
    routed = getattr(link, "routed_device", None)
    if routed and not routed.get("transient") and routed.get("id"):
        return _CopyTarget(routed["id"], tuple(frame_devices.pinned_keys(routed["id"])))
    return None  # user-managed SSH aliases use their own host key policy


@dataclass(frozen=True)
class Download:
    source: Path
    replace: bool = False
    selected: Optional[str] = None
    target: Optional[_CopyTarget] = None


def _source_failure(error):
    # The job already names the file locally. Neither the path nor the OS
    # exception text (which may include it) belongs in a diagnostic.
    if isinstance(error, (FileNotFoundError, NotADirectoryError, IsADirectoryError)):
        return _CopyGuidance("The file is no longer available. Choose it again.", 400)
    reason = os.strerror(error.errno) if error.errno else "I/O error"
    return Failure(f"Could not read the selected file ({reason}).", 400)


def _source_stat(path):
    info = path.stat()
    # On Windows Python 3.12, stat(path) reports creation time as ctime
    # while fstat can report change time. Use handle times throughout.
    if hasattr(info, "st_file_attributes") and hasattr(info, "st_birthtime_ns") and stat.S_ISREG(info.st_mode):
        with path.open("rb") as src:
            opened = os.fstat(src.fileno())
        if not os.path.samestat(info, opened):
            raise _CopyGuidance("The file changed. Choose it again.", 409)
        return opened
    return info


def _selection(info):
    # Keep file IDs and nanosecond times exact across the JSON round trip.
    key = f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"
    return f"{key}:{info.st_birthtime_ns}" if hasattr(info, "st_birthtime_ns") else key


@dataclass(frozen=True)
class _CopySource:
    path: Path
    fd: int
    original: os.stat_result
    target: Optional[_CopyTarget]

    def check(self):
        if self.target:
            self.target.check()
        # A move can change ctime, but it can also hide a write that restored
        # mtime. Require both the open file and the chosen name to still match.
        try:
            selected = _selection(self.original)
            if _selection(os.fstat(self.fd)) == selected and _selection(_source_stat(self.path)) == selected:
                return
        except OSError as error:
            raise _source_failure(error) from None
        raise _CopyGuidance("The file changed while copying. Choose it again.", 409)


def _open_source(path, selected, target):
    try:
        src = open(path, "rb")
    except OSError as error:
        if selected is not None:
            raise _source_failure(error) from None
        raise Failure(f"{path.name} is no longer available on this computer", 400) from None
    try:
        if selected is None:
            return src, None
        info = os.fstat(src.fileno())
        if _selection(info) != selected:
            raise _CopyGuidance("The file changed while waiting. Choose it again.", 409)
        if target:
            target.check()
        return src, _CopySource(path, src.fileno(), info, target)
    except BaseException as error:
        src.close()
        if isinstance(error, OSError):
            raise _source_failure(error) from None
        raise


def push_file(path, dest="Downloads/", *, report=None, cancel=None):
    """Keep both user downloads unless explicitly replacing. Internal destinations own their paths."""
    dest_dir = dest.rstrip("/")
    if isinstance(path, Download):
        selected, target = path.selected, path.target
        path, replace = path.source, path.replace
    else:
        selected = target = None
        path, replace = Path(path), dest_dir != "Downloads"
    name = path.name
    if cancel:
        cancel.check()
    try:
        total_bytes = path.stat().st_size
    except OSError as error:
        if selected is not None:
            raise _source_failure(error) from None
        raise Failure(f"{name} is no longer available on this computer", 400) from None
    timeout = _get("_push_timeout")(total_bytes)
    emit = _progress_emitter(report, name, total_bytes)
    # Not on Windows: a Windows rsync (cwRsync, MSYS2) wouldn't take our POSIX -e quoting.
    rsync_exe = None if _get("frame_host").WINDOWS else _get("shutil").which("rsync")
    use_rsync = (bool(rsync_exe)
                 and _get("_rsync_supports_progress2")(rsync_exe)
                 and _get("ssh")("command -v rsync >/dev/null && echo yes || true", copy_target=target).strip() == "yes")
    args = (name, dest_dir, total_bytes, timeout, emit, cancel, replace)
    if use_rsync:
        # Finish remote setup before checking the local file for changes.
        dest_dir_q = f'"$HOME"/{shlex.quote(dest_dir)}' if dest_dir else '"$HOME"'
        if cancel:
            cancel.check()
        _get("ssh")(f"mkdir -p -- {dest_dir_q}", timeout=30, copy_target=target)
        if cancel:
            cancel.check()
        if selected is None:
            return _get("_push_file_rsync")(path, *args)
        # rsync -L follows the inherited descriptor, never a later occupant of
        # the selected path. Where /dev/fd can't do that, stream over SSH.
        src, source = _open_source(path, selected, target)
        with src:
            pinned = Path(f"/dev/fd/{source.fd}")
            try:
                available = os.path.samestat(pinned.stat(), source.original)
            except OSError:
                available = False
            if available:
                return _get("_push_file_rsync")(pinned, *args, source=source)
    return _get("_push_file_ssh_stream")(path, *args, selected=selected, target=target)


def _local_file_info(body, *, allow_title=False):
    """Validate the desktop selection. Only title inspection accepts hidden game files."""
    if _get("os").environ.get("FRAME_CONTROL_APP") != "1":
        raise Failure("Direct file copy needs the Frame Control desktop app", 403)
    raw = body.get("path")
    if not isinstance(raw, str) or "\x00" in raw:
        raise Failure("Choose a file on this computer", 400)
    path = Path(raw)
    title = allow_title and path.name.lower().endswith((".zip", ".exe"))
    if not path.is_absolute() or not path.name or (path.name.startswith(".") and not title):
        raise Failure("Choose a regular file with a visible name", 400)
    if any(ord(c) < 32 or ord(c) == 127 for c in path.name):
        raise Failure("Choose a file whose name has no control characters", 400)
    try:
        info = _source_stat(path)
    except OSError:
        raise Failure("That file is no longer available on this computer", 400) from None
    if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
        raise Failure("Choose a nonempty regular file", 400)
    if "selection" in body:
        token = body["selection"]
        if not isinstance(token, str) or token.partition("|")[0] != _selection(info):
            raise Failure("The file changed while waiting. Choose it again.", 409)
    return path, info


def _validate_local_file(body, *, allow_title=False):
    return _local_file_info(body, allow_title=allow_title)[0]


def _prepare_download(file, target_tag):
    if file is None:  # handled by another importer in the same drop
        return None
    if not isinstance(file, dict) or not isinstance(file.get("modified"), int):
        raise Failure("Choose the files again.", 400)
    _, info = _local_file_info(file, allow_title=True)
    # The desktop File API gives modification times rounded to milliseconds.
    if info.st_size != file.get("size") or abs(info.st_mtime_ns // 1_000_000 - file["modified"]) > 1:
        raise Failure("The file changed. Choose it again.", 409)
    return _selection(info) + target_tag


# Only failures before a remote command could start. Friendly messages also
# cover authentication failures and dropped sessions, which must not replay.
_COPY_CONNECT_FAILURE = re.compile(
    r"^(?:ssh: connect to host \S+ port [0-9]+: (?:Operation timed out|Connection timed out|Host is down|"
    r"No route to host|Network is unreachable|Connection refused|Unknown error)|"
    r"banner exchange: Connection to UNKNOWN port -1: Connection refused|"
    r"Connection timed out during banner exchange|"
    r"kex_exchange_identification: (?:read: Connection reset by peer|Connection closed by remote host))\r?$", re.M)


def _configured_copy_route(link):
    # Link pins the route throughout a job. Its retry timer disappears during
    # probes and can also be set for the implicit alias on a fresh install.
    device = link.routed_device if link else None
    if not device or device.get("none"):
        return False
    if not device.get("transient"):
        return bool(device.get("addresses"))
    return bool((_get("FRAME_FROM_ENV") and link.override == device["alias"]) or device.get("proxied") or
                device.get("frozen_host") not in (None, device["alias"]))


def _wait_for_copy_retry(link, generation, error, attempt, cancel, check_target):
    """Follow the connector's schedule, waking early for a new connection."""
    delay = frame_link.RETRY[min(attempt, len(frame_link.RETRY) - 1)]
    if not link:
        cancel.wait(delay)
        return
    previous = link.snapshot().get("status_id")
    link.lost(str(error), generation)
    checked = None
    while True:
        cancel.wait(1)
        state = link.snapshot()
        revision = state.get("devices_rev"), state.get("attempt")
        check_target(refresh=revision != checked)
        checked = revision
        if state["phase"] == "connected" and state.get("status_id") != previous:
            return
        problem = state.get("error") or {}
        if state["phase"] == "failed" and (problem.get("hostkey") or problem.get("auth") == "denied"):
            raise _CopyGuidance(f"{problem['message']} Then choose the file again.", 409)
        delay -= 1
        # The connector already backs off while looking for a sleeping headset.
        # Don't start another file stream during those probes. A bare SSH alias
        # without scheduled retries still gets the timed attempt.
        looking = (state["phase"] == "connecting" or
                   (state.get("retry_at") and problem.get("stage") in ("network", "find")))
        if delay <= 0 and not looking:
            return


def transfer_local(body):
    """Copy a desktop-selected file without a second, size-limited HTTP upload to /tmp."""
    if _get("os").environ.get("FRAME_CONTROL_APP") != "1":
        raise Failure("Direct file copy needs the Frame Control desktop app", 403)
    if body.get("action") == "prepare":
        files = body.get("files")
        if not isinstance(files, list):
            raise Failure("Choose files on this computer", 400)
        # Keep the original indices, including placeholders for other importers.
        target = _copy_target(_get("LINK"))
        target_tag = target.tag() if target else ""
        selections = []
        for file in files:
            try:
                selections.append(_prepare_download(file, target_tag))
            except Failure as error:
                selections.append({"error": str(error)})
        return {"selections": selections}
    if body.get("action") != "copy-local":
        raise Failure("Choose a file on this computer", 400)
    replace = body.get("replace", False)
    if not isinstance(replace, bool):
        raise Failure("Replace must be true or false", 400)
    source, original = _local_file_info(body)
    selected = _selection(original)
    link = _get("LINK")
    generation = link.gen if link else None
    alias = _get("FRAME")
    target = _copy_target(link)
    if "selection" in body and body["selection"] != selected + (target.tag() if target else ""):
        raise Failure(_VERIFY_COPY, 409)
    path = Download(source, replace, selected, target)

    def check_target(*, refresh):
        if link is not _get("LINK") or (link and generation != link.gen) or alias != _get("FRAME"):
            raise _CopyGuidance("The headset changed. Choose the file again.", 409)
        if refresh and target and not link.refresh_copy_addresses(generation, target.pins):
            raise _CopyGuidance(_VERIFY_COPY, 409)

    def work(report, cancel):
        attempt = 0
        while True:
            _get("ensure_master")()
            cancel.check()
            check_target(refresh=attempt > 0)
            if attempt:
                try:
                    current = _source_stat(source)
                except OSError as error:
                    raise _source_failure(error) from None
                if _selection(current) != selected:
                    raise _CopyGuidance("The file changed while waiting. Choose it again.", 409)
            try:
                return {"message": _get("push_file")(path, report=report, cancel=cancel)}
            except Failure as error:
                # Only a failed connection, before the remote rename. After that point
                # a missing reply could mean the file was already saved.
                # Remote output also means the command ran, even if stderr looks like SSH.
                if (cancel._publishing or getattr(error, "had_output", False)
                        or not getattr(error, "frame_link_failed", False)):
                    raise
                if re.search(r"^ssh: Could not resolve hostname ", str(error), re.M):
                    if not _configured_copy_route(link):
                        raise _CopyGuidance(
                            "Run Set Up Connection to add a headset, then choose the file again.", 400) from None
                elif not _COPY_CONNECT_FAILURE.search(str(error)):
                    raise
                if target and not target.pins:
                    raise _CopyGuidance(_VERIFY_COPY, 409) from None
                report("The headset is out of reach. Copying will resume when it reconnects.")
                _wait_for_copy_retry(link, generation, error, attempt, cancel, check_target)
                attempt += 1

    return _get("start_job")(f"Copy {path.source.name} to ~/Downloads", work, progress=True, cancellable=True, transfer=True)
