"""Copy new screenshots and Steam clips from the headset to this computer on their own.

Off until it's turned on in Settings. Then a worker in the server looks about once a
minute, while a headset is connected and nothing else is running on it, and copies
what's new with the same code as Save and Export: screenshots to ~/Pictures/SteamFrame,
saved Steam clips to ~/Videos/SteamFrame.

- Each kind starts with captures newer than the moment its switch was turned on,
  so enabling it doesn't copy the back-catalogue; Copy everything now does that, once.
- What it has copied is remembered per headset (auto-sync.json in the app's data
  folder), so a file deleted from this computer isn't copied again.
- A clip Steam is still writing (a chunk changed in the last SETTLE seconds) waits
  for the next look. Steam's background recording is never copied: it's a rolling
  buffer, not something anyone chose to keep.
- When this computer runs out of space it pauses and says so, until Resume.
- When the headset can't be reached it waits longer each time, up to MAX_BACKOFF.

The server supplies how to reach the headset, so this can be tested without one:
  list_shots(device) -> {"shots": [{"id", "time", "saved"}...]}
  save_shots(device, ids) copies those screenshots here
  list_clips(device) -> {"clips": [{"id", "kind", "time", "idle", "saved"}...]}
  export_clip(device, id) exports one clip here
  device() -> the connected headset's id, or None
  busy() -> True while other work runs on the headset (installs, jobs, a recording)
  offline(error) -> a plain message if the error means the headset couldn't be reached
"""
import errno
import json
import math
import os
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path

import frame_devices
import frame_host

INTERVAL = 60  # seconds between looks
BUSY_WAIT = 15  # something else is running: look again soon
MAX_BACKOFF = 15 * 60  # the longest wait while the headset can't be reached
SETTLE = 30  # a clip written to within this many seconds is still being recorded
MIN_FREE = 512 * 1024**2  # pause below this much free space on this computer
KEEP = 5000  # copied ids remembered per headset and kind
BATCH = 100  # screenshots per copy
TRIES = 3  # failed attempts per item until Resume, Copy everything now, or restart
SWITCHES = {"shots": "screenshots", "clips": "clips"}
_WRITERS = threading.Lock()  # POSIX record locks only exclude other processes


class DiskFull(Exception):
    def __init__(self, kind, message):
        super().__init__(message)
        self.kind = kind


def free_space(folder):
    """Free bytes on the disk `folder` is (or will be) on."""
    p = Path(folder)
    while not p.exists() and p != p.parent:
        p = p.parent
    return shutil.disk_usage(p).free


def disk_full(error):
    """Whether an error means this computer ran out of space (not the headset)."""
    if isinstance(error, OSError) and error.errno == errno.ENOSPC:
        return True
    text = str(error)
    return "No space left on device" in text or "free space on this computer" in text


def _defaults():
    return {"screenshots": False, "clips": False, "since": None, "sinceByKind": {}, "synced": {},
            "paused": None, "pauseId": None, "checked": None, "copied": 0, "copied_time": None, "error": None, "waiting": 0}


def _finite_timestamp(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return value if math.isfinite(value) else None
        except OverflowError:  # JSON integers can exceed the range of a float
            return None
    return None


class AutoSync:
    def __init__(self, list_shots, save_shots, list_clips, export_clip, device, busy, offline=lambda e: None,
                 shots_folder=None, clips_folder=None, path=None, clock=time.time, space=free_space):
        self.list_shots, self.save_shots = list_shots, save_shots
        self.list_clips, self.export_clip = list_clips, export_clip
        self.device, self.busy, self.offline = device, busy, offline
        self.shots_folder = Path(shots_folder or Path.home() / "Pictures" / "SteamFrame")
        self.clips_folder = Path(clips_folder or Path.home() / "Videos" / "SteamFrame")
        self.path = Path(path or frame_host.data_dir("auto-sync.json"))
        self.clock, self.space = clock, space
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._pending_off = set()  # a failed disable still applies here until it can be saved
        self._pending_pause = None  # the full disk may also prevent saving the pause
        self._revision = 0  # automatic passes retire when their settings change
        self._request_id = 0  # a new request can replace one on the same headset
        self._manual_device = None  # Copy everything now and its retries belong to this headset
        self._running = False
        self._backoff = 0
        self._tries = {}  # (device, id) -> failed attempts this run
        self._failures = {}  # last error for each failed item, including exhausted retries
        self._errors = []  # this pass's, for the page
        self._s = self._load()

    # ---- settings and what the page shows ----
    def _load(self, current=None):
        s = _defaults()
        self._disk = current or frame_host.load_saved(self.path)
        saved, self._problem = self._disk
        s.update({k: v for k, v in (saved or {}).items() if k in s})
        s["screenshots"], s["clips"] = s["screenshots"] is True, s["clips"] is True
        s["since"] = _finite_timestamp(s["since"])
        s["checked"] = _finite_timestamp(s["checked"])
        s["copied_time"] = _finite_timestamp(s["copied_time"])
        s["copied"] = s["copied"] if isinstance(s["copied"], int) and not isinstance(s["copied"], bool) and s["copied"] >= 0 else 0
        s["waiting"] = s["waiting"] if isinstance(s["waiting"], int) and not isinstance(s["waiting"], bool) and s["waiting"] >= 0 else 0
        s["paused"] = s["paused"] if isinstance(s["paused"], str) and s["paused"] else None
        s["pauseId"] = s["pauseId"] if s["paused"] and isinstance(s["pauseId"], str) else None
        s["error"] = s["error"] if isinstance(s["error"], str) and s["error"] else None
        raw_synced = s["synced"] if isinstance(s["synced"], dict) else {}
        clean_synced = {}
        for dev, per in raw_synced.items():
            if not isinstance(dev, str) or not isinstance(per, dict):
                continue
            clean_per = {}
            for kind, ids in per.items():
                if isinstance(kind, str) and isinstance(ids, list):
                    clean_per[kind] = [i for i in ids if isinstance(i, str)][-KEEP:]
            if clean_per:
                clean_synced[dev] = clean_per
        s["synced"] = clean_synced
        raw_by_kind = s["sinceByKind"] if isinstance(s["sinceByKind"], dict) else {}
        # Only legacy settings predate per-kind dates. A missing or invalid date
        # in a newer file must never turn an automatic pass into a full import.
        legacy = "sinceByKind" not in (saved or {})
        s["sinceByKind"] = {}
        for kind, key in SWITCHES.items():
            start = s["since"] if legacy else _finite_timestamp(raw_by_kind.get(kind))
            s["sinceByKind"][kind] = start
            if s[key] and (start is None or start <= 0):
                self._problem = frame_host.DAMAGED
        if frame_host.loses(saved, s):
            self._problem = frame_host.DAMAGED
        self._replacing_damage = self._problem == frame_host.DAMAGED
        if self._problem:
            s["screenshots"] = s["clips"] = False
        return s

    def _ready(self):
        """Only an explicit choice may replace damaged history, after keeping a copy."""
        self._refresh()
        if self._problem:
            frame_host.before_saving(self.path, self._problem)
            self._problem = None

    def _refresh(self):
        """Retire a stale pass and use the same validation as startup. Keep completed work."""
        current = frame_host.load_saved(self.path)
        # Python considers True and 1 equal. A change of JSON type needs startup validation too.
        if json.dumps(current) == json.dumps(self._disk):
            return False
        self._revision += 1
        copied, self._s = self._s["synced"], self._load(current)
        if self._problem:
            self._manual_device = None
        elif self._pending_off:
            self._apply_switches(dict.fromkeys(self._pending_off, False))
        self._retire_pause()
        for device, per in copied.items():
            for kind, ids in per.items():
                known = self._s["synced"].setdefault(device, {}).setdefault(kind, [])
                there = set(known)
                known.extend(i for i in ids if i not in there)
                del known[:-KEEP]

        return True

    def _apply_switches(self, changes):
        was = self.enabled()
        before = self._s["screenshots"], self._s["clips"]
        for kind, key in SWITCHES.items():
            if key in changes:
                if bool(changes[key]) and not self._s[key]:
                    self._s["sinceByKind"][kind] = self.clock()
                self._s[key] = bool(changes[key])
        if before != (self._s["screenshots"], self._s["clips"]):
            self._revision += 1
            self._retire_pause()
        if self.enabled() and (not was or self._s["since"] is None):
            self._s["since"] = self.clock()
        if not self.enabled():
            self._s["error"], self._s["waiting"] = None, 0

    def _retire_pause(self):
        """An unsaved pause belongs to its request or uninterrupted automatic start date."""
        if not self._pending_pause:
            return
        kind, since, _, _ = self._pending_pause
        if not self._problem and self._s["paused"]:
            self._pending_pause = None  # a peer already saved a pause, keep its identity on retry
        elif since is None:  # manual requests survive toggle changes but not cancellation
            if self._manual_device is None:
                self._pending_pause = None
        elif not self._problem and (not self._s[SWITCHES[kind]] or self._s["sinceByKind"][kind] != since):
            self._pending_pause = None

    def _snapshot(self, resume=None):
        if resume is not None:
            # A peer can resume and run out of space again with the very same message.
            # Older files have only the message. A switch edit preserves both fields.
            if self._s["paused"] and any(self._s[k] != resume[k] for k in ("paused", "pauseId")):
                raise frame_host.CantReplace("Copying paused again in another window. Check the free space and try again.")
            error = self._s["error"]
            return dict(self._s, paused=None, pauseId=None, error=None if error == resume["error"] else error)
        if self._pending_pause:
            _, _, message, pause_id = self._pending_pause
            return dict(self._s, paused=message, pauseId=pause_id, error=message)
        return self._s

    def _save(self, changes=None, *, resume=None):
        if self._problem:
            return
        if changes is not None:
            self._apply_switches(changes)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Stage independently. Only the final read and publication need to exclude other writers.
            with tempfile.TemporaryDirectory(dir=self.path.parent) as folder:
                tmp = Path(folder) / self.path.with_suffix(".tmp").name
                staged = self._snapshot(resume)
                tmp_text = json.dumps(staged, indent=1)
                tmp.write_text(tmp_text, encoding="utf-8")
                with _WRITERS, frame_devices.file_lock(self.path.with_suffix(".lock")):
                    if self._refresh():
                        if self._problem:
                            if resume is not None:
                                raise frame_host.CantReplace("Can't read the copy settings. Check them and try again.")
                            return
                        # Replay only the local decision on top of the peer's history and choices.
                        if changes is not None:
                            self._apply_switches(changes)
                        elif resume is None and not self._pending_pause:
                            return
                        staged = self._snapshot(resume)
                        tmp_text = json.dumps(staged, indent=1)
                        tmp.write_text(tmp_text, encoding="utf-8")
                    os.replace(tmp, self.path)
                    self._disk = (json.loads(tmp_text), None)
                    self._s = staged
                    self._pending_pause = None
                    self._pending_off.clear()
                    self._replacing_damage = False
        except OSError as e:
            if self._replacing_damage:
                self._problem = frame_host.DAMAGED
                self._s["screenshots"] = self._s["clips"] = False
                self._manual_device = None
                self._revision += 1
            elif self._pending_off:
                # Even a later request to turn it back on must save successfully first.
                self._apply_switches(dict.fromkeys(self._pending_off, False))
            if resume is not None:
                raise frame_host.CantReplace(f"Couldn't save the copy settings ({e.strerror or e}). Try again.") from e

    def enabled(self):
        with self._lock:
            return self._s["screenshots"] or self._s["clips"]

    def state(self):
        with self._lock:
            s = self._snapshot()
            if self._pending_off:
                kinds = " and ".join(sorted(self._pending_off))
                s = {**s, "error": f"Couldn't save the change. Automatic copying of {kinds} is off here, but may continue "
                                   "in other windows or after a restart. Keep this window open to retry."}
            return {"problem": self._problem} | {k: s[k] for k in ("screenshots", "clips", "since", "paused", "checked", "copied",
                                      "copied_time", "error", "waiting")} | {
                "pending": self._manual_device is not None and self._manual_device == self.device(),
                "running": self._running,
                "sinceByKind": dict(s["sinceByKind"]),
                "folders": {"shots": str(self.shots_folder), "clips": str(self.clips_folder)}}

    def update(self, changes):
        """{"screenshots": bool, "clips": bool}: enabling each kind starts its date now."""
        if not isinstance(changes, dict):
            changes = {}
        with self._lock:
            self._pending_off.update(k for k in ("screenshots", "clips") if k in changes and not changes[k])
            self._ready()
            self._save(changes)
        self._wake.set()
        return self.state()

    def _resume(self):
        # Only clear local retries and accept a new request after saving the unpause.
        observed = self._s
        self._ready()
        self._save(resume=observed)
        self._tries.clear()
        self._failures.clear()
        self._backoff = 0

    def copy_all(self, device=None):
        """Copy everything on the requested headset that isn't on this computer, once (also resumes)."""
        if device is None:
            device = self.device()
        with self._lock:
            self._resume()
            self._request_id += 1
            self._manual_device = device
        self._wake.set()
        return self.state()

    def resume(self):
        with self._lock:
            self._resume()
        self._wake.set()
        return self.state()

    # ---- the worker ----
    def run(self, stop):
        """Until `stop` (a threading.Event) is set."""
        while not stop.is_set():
            delay = self.tick()
            self._wake.wait(delay)
            self._wake.clear()

    def tick(self):
        """One look. -> seconds until the next."""
        with self._lock:
            self._refresh()
            if self._problem:
                return INTERVAL
            if self._pending_off or self._pending_pause:
                self._save(dict.fromkeys(self._pending_off, False) if self._pending_off else None)
                if self._problem or self._pending_pause:
                    return INTERVAL
            if self._manual_device is None and not self.enabled():
                return INTERVAL
        device = self.device()
        if not device:
            return INTERVAL  # nothing connected: nothing to ask
        with self._lock:
            want_all = device == self._manual_device
            shots = self._s["screenshots"] or want_all
            clips = self._s["clips"] or want_all
            if not (shots or clips) or self._s["paused"]:
                return INTERVAL
            since = None if want_all else dict(self._s["sinceByKind"])
            revision = None if want_all else self._revision
            request_id = self._request_id
        if self.busy():
            return BUSY_WAIT
        with self._lock:
            self._running = True
        self._errors = []
        try:
            copied, waiting, done = self._pass(device, shots, clips, since, revision)
        except DiskFull as e:
            with self._lock:
                current = device == self._manual_device if want_all else revision == self._revision
                if current and request_id == self._request_id:
                    self._pending_pause = (e.kind, None if want_all else since[e.kind], str(e), uuid.uuid4().hex)
                    self._save()
            return INTERVAL
        except Exception as e:
            friendly = self.offline(e)
            with self._lock:
                if request_id != self._request_id or (revision is not None and revision != self._revision):
                    return INTERVAL
                self._backoff = min(max(self._backoff * 2, INTERVAL * 2), MAX_BACKOFF)
                self._s["error"] = friendly or str(e)
                self._save()
                return self._backoff
        finally:
            with self._lock:
                self._running = False
        with self._lock:
            retired = request_id != self._request_id or (revision is not None and revision != self._revision)
            if copied:
                self._s.update(copied=copied, copied_time=self.clock())
            if retired:
                if copied:
                    self._save()
                return INTERVAL
            self._backoff = 0
            self._s.update(checked=self.clock(), waiting=waiting)
            if done:
                self._s["error"] = self._errors[0] if self._errors else None
                # Keep manual work available for unsettled clips and bounded
                # retries, including Resume when the automatic switches are off.
                if want_all and self._manual_device == device and not waiting and not self._errors:
                    self._manual_device = None
            self._save()
        return INTERVAL if done else BUSY_WAIT

    def _synced(self, device, kind):
        with self._lock:
            per = self._s["synced"].get(device)
            if not isinstance(per, dict):
                return set()
            items = per.get(kind)
            return set(items) if isinstance(items, list) else set()

    def _mark(self, device, kind, ids):
        with self._lock:
            for item in ids:
                self._tries.pop((device, item), None)
                self._failures.pop((device, item), None)
            per = self._s["synced"].get(device)
            if not isinstance(per, dict):
                per = {}
                self._s["synced"][device] = per
            have = per.get(kind)
            if not isinstance(have, list):
                have = []
            seen = set(have)
            new = []
            for i in ids:
                if i not in seen:
                    seen.add(i)
                    new.append(i)
            if new:
                per[kind] = (have + new)[-KEEP:]
                self._save()

    def _room(self, kind):
        folder = self.shots_folder if kind == "shots" else self.clips_folder
        if self.space(folder) < MIN_FREE:
            raise DiskFull(kind, f"Paused: this computer is nearly out of space ({folder} has under "
                                 f"{MIN_FREE // 1024**2} MB free). Free some space, then press Resume.")

    def _failed(self, device, kind, item, error):
        if disk_full(error):
            raise DiskFull(kind, "Paused: this computer ran out of space while copying. Free some space, "
                                 "then press Resume.")
        if self.offline(error):
            raise error
        with self._lock:
            key = (device, item)
            self._tries[key] = self._tries.get(key, 0) + 1
            message = f"Couldn't copy {item.rsplit('/', 1)[-1]}: {error}"
            if self._tries[key] >= TRIES:
                message += ". Automatic retries stopped. Press Resume to try again."
            self._failures[key] = message
            self._errors.append(message)

    def _retry_allowed(self, device, item):
        with self._lock:
            key = (device, item)
            if self._tries.get(key, 0) < TRIES:
                return True
            self._errors.append(self._failures[key])
            return False

    def _interrupted(self, device, revision):
        if self.busy() or self.device() != device:
            return True
        with self._lock:
            self._refresh()
            if self._problem or self._s["paused"]:
                return True
            # A peer's history or toggle change doesn't cancel a manual request.
            # Automatic listings still belong to the settings that started them.
            if revision is None:
                return device != self._manual_device
            return revision != self._revision

    def _pass(self, device, shots, clips, since, revision):
        """-> (copied, clips still being written, finished without stopping for other work)."""
        copied = waiting = 0
        if shots:
            if self._interrupted(device, revision):
                return copied, waiting, False
            raw_shots = self.list_shots(device)
            raw_list = raw_shots.get("shots") if isinstance(raw_shots, dict) else []
            listing = [s for s in (raw_list if isinstance(raw_list, list) else [])
                       if isinstance(s, dict) and isinstance(s.get("id"), str) and s["id"]
                       and _finite_timestamp(s.get("time")) is not None]
            if self._interrupted(device, revision):
                return copied, waiting, False
            done = self._synced(device, "shots")
            self._mark(device, "shots", [s["id"] for s in listing if s.get("saved")])
            todo = [s["id"] for s in sorted(listing, key=lambda s: s["time"])
                    if not s.get("saved") and (since is None or (s["time"] >= since["shots"] and s["id"] not in done))
                    and self._retry_allowed(device, s["id"])]
            for i in range(0, len(todo), BATCH):
                if self._interrupted(device, revision):
                    return copied, waiting, False
                self._room("shots")
                if self._interrupted(device, revision):
                    return copied, waiting, False
                batch = todo[i:i + BATCH]
                try:
                    self.save_shots(device, batch)
                except Exception as e:
                    for item in batch:
                        self._failed(device, "shots", item, e)
                    continue
                if self.device() != device:
                    return copied, waiting, False
                self._mark(device, "shots", batch)
                copied += len(batch)
        if clips:
            if self._interrupted(device, revision):
                return copied, waiting, False
            raw_clips = self.list_clips(device)
            raw_list = raw_clips.get("clips") if isinstance(raw_clips, dict) else []
            listing = [c for c in (raw_list if isinstance(raw_list, list) else [])
                       if isinstance(c, dict) and c.get("kind") == "clip"
                       and isinstance(c.get("id"), str) and c["id"]
                       and _finite_timestamp(c.get("time")) is not None]
            if self._interrupted(device, revision):
                return copied, waiting, False
            done = self._synced(device, "clips")
            self._mark(device, "clips", [c["id"] for c in listing if c.get("saved")])
            for c in sorted(listing, key=lambda c: c["time"]):
                if c.get("saved"):
                    continue
                if since is not None and (c["time"] < since["clips"] or c["id"] in done):
                    continue
                if not self._retry_allowed(device, c["id"]):
                    continue
                idle = _finite_timestamp(c.get("idle"))
                if idle is None or idle < SETTLE:
                    waiting += 1  # still being written: copied on a later look
                    continue
                if self._interrupted(device, revision):
                    return copied, waiting, False
                self._room("clips")
                if self._interrupted(device, revision):
                    return copied, waiting, False
                try:
                    self.export_clip(device, c["id"])
                except Exception as e:
                    self._failed(device, "clips", c["id"], e)
                    continue
                if self.device() != device:
                    return copied, waiting, False
                self._mark(device, "clips", [c["id"]])
                copied += 1
        return copied, waiting, True
