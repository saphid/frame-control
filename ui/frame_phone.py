"""Phone notifications in the headset. Frame Control's server runs this ON the Frame.

An Android phone running the KDE Connect app pairs with the kdeconnectd that
Frame Control already ships for the keyboard and trackpad (frame_input_agent.py).
A detached worker (--watch) follows KDE Connect's D-Bus signals and shows the
phone's notifications, incoming and missed calls, and pairing requests with
SteamVR's `vrcmd --notify`. Off unless turned on; see docs/phone-notifications.md.

Nothing a phone sends (notification text, numbers, contact names) is written to
disk or logged: the state file holds only counts and an error.

D-Bus names below were read from KDE Connect 24.02.2 on a real Frame (19 Dec 2026),
including the telephony object's misspelt path (/telepony) in that release.

CLI: frame_phone.py '<json>' (see validate); prints one JSON object, or
{"error": ...} and exits 1. frame_phone.py --watch runs the worker.
Standard library only: this runs on the Frame's own Python.
"""
import contextlib
import json
import os
import re
import secrets
import selectors
import signal
import struct
import subprocess
import sys
import time
from pathlib import Path

try:
    import frame_input_agent as agent
except ImportError:  # no fcntl: the desktop server on Windows imports this only for validate()
    agent = None

CONFIG = Path.home() / ".config/frame-control/phone.json"
STATE = Path.home() / ".local/state/frame-control/phone"
VRCMD = "/opt/steamvr/bin/linuxarm64/vrcmd"
MONITOR = ["dbus-monitor", "--session", "type='signal',path_namespace='/modules/kdeconnect'"]

ACTIONS = ("status", "enable", "disable", "options", "accept", "reject", "unpair", "ring", "closeapp", "test")
PRIVACY = ("full", "app")
PRIVACY_CHANGED = "The shared phone setting changed. Check what’s selected and choose again."
DEVICE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
# What a paired phone may do on the Frame. Everything else it supports (mousepad, clipboard,
# share, contacts, runcommand, sftp, remotekeyboard, ...) is switched off for it.
ALLOWED_PLUGINS = frozenset({
    "kdeconnect_notifications", "kdeconnect_telephony", "kdeconnect_findmyphone",
    "kdeconnect_ping", "kdeconnect_battery", "kdeconnect_connectivity_report"})

DAEMON = "/modules/kdeconnect"
D = "org.kde.kdeconnect.daemon"
DEV = "org.kde.kdeconnect.device"
NOTIFICATIONS = "org.kde.kdeconnect.device.notifications"
NOTIFICATION = "org.kde.kdeconnect.device.notifications.notification"
GET_ALL = "org.freedesktop.DBus.Properties.GetAll"
TELEPHONY = "org.kde.kdeconnect.device.telephony"
DEVICE_PATH = re.compile(r"/modules/kdeconnect/devices/([A-Za-z0-9_-]{1,64})(?:/.*)?")
NOTIFICATION_PATH = re.compile(r"(/modules/kdeconnect/devices/[A-Za-z0-9_-]{1,64}/notifications)/([A-Za-z0-9_-]{1,64})")

TICK = 5  # seconds between checks that it's still on and KDE Connect still runs
BEAT = 30  # seconds between heartbeats in the state file
STALE = 90  # a heartbeat older than this: the worker is stuck


# ---- requests -------------------------------------------------------------------

def privacy_fields(body):
    if body.get("privacy") not in PRIVACY:
        raise ValueError('privacy must be "full" or "app"')
    fields = {"privacy": body["privacy"]}
    if "privacyRevision" in body:
        revision = body["privacyRevision"]
        if not isinstance(revision, str) or not re.fullmatch(r"initial|[0-9a-f]{32}", revision):
            raise ValueError(PRIVACY_CHANGED)
        fields["privacyRevision"] = revision
    return fields


def validate(body):
    """The request as this file acts on it; ValueError for anything else."""
    if not isinstance(body, dict) or body.get("action") not in ACTIONS:
        raise ValueError("Choose status, enable, disable, options, accept, reject, unpair, ring, closeapp or test")
    action = body["action"]
    out = {"action": action}
    if action in ("enable", "options"):
        out.update(privacy_fields(body))
    if action in ("accept", "reject", "unpair", "ring"):
        device = body.get("device")
        if not isinstance(device, str) or not DEVICE_ID.fullmatch(device):
            raise ValueError("Choose a phone")
        out["device"] = device
    if action == "accept":
        shown = body.get("key")
        if not isinstance(shown, str) or not re.fullmatch(r"[0-9a-fA-F]{8}", shown):
            raise ValueError("Wait for the pairing key and compare it with your phone.")
        out["key"] = shown
    if action == "enable":
        folder, packages = body.get("folder", ""), body.get("packages", [])
        if not isinstance(folder, str) or not isinstance(packages, list) or not all(
                isinstance(p, (list, tuple)) and len(p) == 2 and all(isinstance(x, str) for x in p) for p in packages):
            raise ValueError("folder and packages are the server's to set")
        out.update(folder=folder, packages=[tuple(p) for p in packages])
    return out


# ---- KDE Connect over D-Bus ----------------------------------------------------

def worker_call(path, member, *args):
    """Use typed JSON for a notification snapshot; qdbus6 flattens property maps to text."""
    if member != GET_ALL:
        return agent.dbus(path, member, *args)
    try:
        result = subprocess.run(["busctl", "--user", "--json=short", "call", "org.kde.kdeconnect", path,
                                 "org.freedesktop.DBus.Properties", "GetAll", "s", *args],
                                capture_output=True, env=agent.bus_env(), timeout=5, check=True)
        props = json.loads(result.stdout)["data"][0]
        return {name: value["data"] for name, value in props.items() if value["type"] in ("b", "s")}
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return None


def lines(out):
    return [line.strip() for line in (out or "").splitlines() if line.strip()]


def is_bridge(device):
    """Frame Control's own keyboard-and-trackpad identities, which also say they're phones."""
    return device.startswith("framecontrol_")


def device_path(device):
    return f"{DAEMON}/devices/{device}"


def prop(call, device, name):
    return call(device_path(device), f"{DEV}.{name}")


def answered(out):
    if out is None:
        raise RuntimeError("KDE Connect on the Frame didn't answer")
    return out


def requests(call):
    """Phones asking to pair right now."""
    return [d for d in lines(call(DAEMON, f"{D}.pairingRequests")) if DEVICE_ID.fullmatch(d) and not is_bridge(d)]


def paired(call):
    return [d for d in lines(call(DAEMON, f"{D}.devices", False, True)) if DEVICE_ID.fullmatch(d) and not is_bridge(d)]


def key(call, device):
    """What KDE's own pairing dialog shows of the verification key: its first 8 characters."""
    return (call(device_path(device), f"{DEV}.verificationKey") or "")[:8]


def snapshot(call):
    name = call(DAEMON, f"{D}.announcedName")
    if name is None:
        return {"daemon": False, "name": None, "pairingRequests": [], "phones": []}
    return {
        "daemon": True, "name": name,
        "pairingRequests": [{"id": d, "name": prop(call, d, "name") or d, "type": prop(call, d, "type") or "",
                             "key": key(call, d)} for d in requests(call)],
        "phones": [{"id": d, "name": prop(call, d, "name") or d, "reachable": prop(call, d, "isReachable") == "true",
                    "paired": prop(call, d, "pairStateAsInt") == "3"} for d in paired(call)],
    }


def _one_of(device, among, gone):
    if not isinstance(device, str) or not DEVICE_ID.fullmatch(device) or is_bridge(device) or device not in among:
        raise ValueError(gone)


def accept(call, device, shown=None):
    _one_of(device, requests(call), "That pairing request has gone. Ask the phone to pair again.")
    if not shown or key(call, device) != shown:
        raise ValueError("The pairing key changed. Compare the new key with your phone.")
    # Recorded before pairing (which loads the plugins), so the phone never gets the others.
    settings_off(call, device, [p for p in lines(call(device_path(device), f"{DEV}.supportedPlugins"))
                                if p not in ALLOWED_PLUGINS])
    answered(call(device_path(device), f"{DEV}.acceptPairing"))
    restrict_plugins(call, device)


def reject(call, device):
    _one_of(device, requests(call), "That pairing request has gone.")
    answered(call(device_path(device), f"{DEV}.cancelPairing"))


def unpair(call, device):
    _one_of(device, paired(call), "That phone isn't paired.")
    # KDE Connect 24.02 can hang or crash unpairing a device that's offline (docs/streaming.md).
    if prop(call, device, "isReachable") != "true":
        raise ValueError("Connect the phone first: KDE Connect on the Frame can hang unpairing a phone that's away."
                         " Or remove the Frame in the phone's KDE Connect app.")
    answered(call(device_path(device), f"{DEV}.unpair"))


def ring(call, device):
    _one_of(device, paired(call), "That phone isn't paired.")
    answered(call(f"{device_path(device)}/findmyphone", "org.kde.kdeconnect.device.findmyphone.ring"))


def restrict_plugins(call, device):
    """Switch off every plugin a phone supports outside ALLOWED_PLUGINS (it applies at once
    and KDE Connect keeps it). Never touches Frame Control's own identities. Returns what it
    switched off.

    Each setPluginEnabled reloads all of the phone's plugins, and each reload asks the phone
    to send every notification again, icons included: 22 times in a second for a new Android
    phone (measured on a real Frame, 21 Dec 2026). So, as KDE's own settings page does, the
    choices go into the device's settings file and one reloadPlugins applies them. Any it
    didn't (the file couldn't be written) are switched off one at a time."""
    if is_bridge(device):
        return []
    path = device_path(device)
    off = [p for p in lines(call(path, f"{DEV}.supportedPlugins"))
           if p not in ALLOWED_PLUGINS and call(path, f"{DEV}.isPluginEnabled", p) == "true"]
    if off and settings_off(call, device, off):
        answered(call(path, f"{DEV}.reloadPlugins"))
    for plugin in off:
        if call(path, f"{DEV}.isPluginEnabled", plugin) == "true":
            answered(call(path, f"{DEV}.setPluginEnabled", plugin, False))
    return off


def settings_off(call, device, plugins):
    """Record `plugins` as off in the [Plugins] group of KDE Connect's settings file for
    `device` (pluginsConfigFile), keeping everything else. KDE Connect rereads it whenever it
    loads the device's plugins. True if written."""
    name = call(device_path(device), f"{DEV}.pluginsConfigFile") or ""
    path = Path(name)
    if not plugins or not path.is_absolute() or ".." in path.parts or path.parts[-2:] != (device, "config"):
        return False
    keys = {f"{p}Enabled" for p in plugins}
    try:
        old = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    except (OSError, UnicodeDecodeError):
        return False
    out, group, end = [], None, None
    for line in old:
        if line.startswith("["):
            group = line.strip()
        elif group == "[Plugins]" and line.partition("=")[0].strip() in keys:
            continue  # rewritten below
        out.append(line)
        if group == "[Plugins]" and line.strip():
            end = len(out)
    ours = [f"{k}=false" for k in sorted(keys)]
    out = out + ["[Plugins]", *ours] if end is None else out[:end] + ours + out[end:]
    tmp = path.with_name(f"{path.name}.{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp.write_text("\n".join(out) + "\n", encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return False
    finally:
        tmp.unlink(missing_ok=True)
    return True


# ---- signals into headset messages ----------------------------------------------

_HEADER = re.compile(r"signal .* path=([^;]*); interface=([^;]*); member=(\S+)")
_ARG = re.compile(r"   (string|object path|boolean|double|byte|u?int(?:16|32|64)) (.*)")


def _closed(quoted):
    """A dbus-monitor string ends here: a closing quote that isn't escaped."""
    body = quoted[1:]
    return body.endswith('"') and (len(body) - len(body[:-1].rstrip("\\")) - 1) % 2 == 0


def _unquote(quoted):
    return re.sub(r"\\(.)", r"\1", quoted[1:-1], flags=re.S)


def parse_monitor(lines_):
    """(path, interface, member, args) for each signal in dbus-monitor's text output.

    Only top-level basic arguments are kept (strings, numbers, bools); containers are skipped.
    """
    msg, pending = None, None
    for line in lines_:
        line = line.rstrip("\r\n")
        if pending is not None:  # a string with a newline in it
            pending += "\n" + line
            if _closed(pending):
                msg[3].append(_unquote(pending))
                pending = None
            continue
        if line and not line[0].isspace():
            if msg:
                yield msg[0], msg[1], msg[2], tuple(msg[3])
            m = _HEADER.fullmatch(line)
            msg = [m[1], m[2], m[3], []] if m else None
            continue
        arg = _ARG.fullmatch(line)
        if msg is None or not arg:
            continue
        kind, value = arg.groups()
        if kind in ("string", "object path"):
            if _closed(value):
                msg[3].append(_unquote(value))
            else:
                pending = value
        elif kind == "boolean":
            msg[3].append(value == "true")
        elif kind == "double":
            msg[3].append(float(value))
        else:
            msg[3].append(int(value))
    if msg:
        yield msg[0], msg[1], msg[2], tuple(msg[3])


def as_update(sig):
    """A notification's own `ready` signal as the notificationUpdated it stands for; any other
    signal unchanged.

    A messaging app puts each new message into the notification its chat already has. KDE
    Connect 24.02 declares notificationUpdated but never sends it: a changed notification only
    says `ready`, from its own object (its Notification::update and show)."""
    path, interface, member, _ = sig
    m = NOTIFICATION_PATH.fullmatch(path)
    if m and interface == NOTIFICATION and member == "ready":
        return m[1], NOTIFICATIONS, "notificationUpdated", (m[2],)
    return sig


def clip(text, limit):
    text = " ".join(str(text).split())  # one line: no newlines or tabs into SteamVR
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


class Forwarder:
    """Turns KDE Connect's D-Bus signals into (urgent, message) pairs to show in the headset.

    Only for paired phones, never Frame Control's own identities. Calls and pairing
    requests are urgent. How many show is up to the Display. What it remembers to
    drop repeats stays in memory.
    """
    REPEAT = 20  # seconds: the same call or pairing request again is a repeat
    MEMORY = 600  # seconds: the same notification with the same content again is a repeat

    def __init__(self, call, privacy="full", clock=time.monotonic):
        self.call, self.privacy, self.clock = call, privacy, clock
        self.seen, self.asking = {}, set()

    def handle(self, path, interface, member, args):
        # KDE Connect 24.02 sends pairingRequestsChanged as a phone connects, before it asks;
        # the request itself is the device's pairStateChanged(2) (measured on a real Frame).
        if path == DAEMON and interface == D and member == "pairingRequestsChanged":
            return self._pairing()
        m = DEVICE_PATH.fullmatch(path or "")
        if not m or is_bridge(m[1]):
            return []
        device = m[1]
        if path == device_path(device) and interface == DEV and member == "pairStateChanged" and args == (2,):
            return self._pairing()
        if interface == NOTIFICATIONS and member in ("notificationPosted", "notificationUpdated") \
                and args and isinstance(args[0], str) and DEVICE_ID.fullmatch(args[0]):
            return self._notification(device, args[0])
        if interface == TELEPHONY and member == "callReceived" and len(args) >= 3:
            return self._call(device, *(str(a) for a in args[:3]))
        return []

    def _paired(self, device):
        return prop(self.call, device, "pairStateAsInt") == "3"

    def forget_notifications(self, device=None, public_id=None):
        self.seen = {k: t for k, t in self.seen.items()
                     if k[0] != "notification" or (device is not None and k[1] != device)
                     or (public_id is not None and k[2] != public_id)}

    def _repeat(self, key, window):
        now = self.clock()
        self.seen = {k: t for k, t in self.seen.items() if now - t < self.MEMORY}
        if key in self.seen and now - self.seen[key] < window:
            return True
        self.seen[key] = now
        return False

    def _notification(self, device, public_id):
        if not self._paired(device):
            return []
        path = f"{device_path(device)}/notifications/{public_id}"
        props = self.call(path, GET_ALL, NOTIFICATION)
        if not isinstance(props, dict) or props.get("silent") is not False:
            return []
        app, title, text = (props.get(name, "") for name in ("appName", "title", "text"))
        if not all(isinstance(value, str) for value in (app, title, text)):
            return []
        if self._repeat(("notification", device, public_id, hash((app, title, text))), self.MEMORY):
            return []
        if self.privacy == "app":
            return [(False, f"Notification from {app}" if app else "Notification")]
        body = " — ".join(x for x in (title, text) if x)
        return [(False, f"{app}: {body}" if app and body else app or body or "Notification")]

    def _call(self, device, event, number, contact):
        kind = {"callReceived": "Incoming call", "ringing": "Incoming call", "missedCall": "Missed call"}.get(event)
        if not kind or not self._paired(device):
            return []
        who = (contact or number).strip() if self.privacy == "full" else ""
        if self._repeat(("call", device, kind, hash(who)), self.REPEAT):
            return []
        return [(True, f"{kind}: {who}" if who else kind)]

    def _pairing(self):
        now = set(requests(self.call))
        new, self.asking = now - self.asking, now
        out = []
        for device in sorted(new):
            if self._repeat(("pairing", device), self.REPEAT):
                continue
            name = prop(self.call, device, "name") or "a phone"
            out.append((True, f"Phone pairing request from {name} (key {key(self.call, device)}). "
                              "Approve it in Frame Control."))
        return out


class Display:
    """SteamVR's notification slot, which holds one message at a time.

    Measured on a real Frame (19 Dec 2026): `vrcmd --notify` keeps its message up
    for 10 s and exits then; another started meanwhile fails at once with
    VROverlayError_KeyInUse (and exit status 0). So messages take turns. Urgent ones
    (calls, pairing requests) go first. While one shows, ordinary notifications
    collapse into the latest, which then says "(+N more)"; the others count as
    skipped. When the slot is someone else's (a Family & comfort reminder), the
    message waits and tries again.
    """
    LIMIT = 200  # characters per message
    RETRY = 2  # seconds before trying a busy slot again

    def __init__(self, start=None, clock=time.monotonic):
        self.start, self.clock = start or start_vrcmd, clock
        self.urgent, self.latest, self.more = [], None, 0
        self.proc, self.message, self.wait_until = None, None, 0.0
        self.shown = self.skipped = 0

    def add(self, urgent, message, source=None):
        if urgent:
            self.urgent.append((message, source))
            return
        if self.latest is not None:
            self.more += 1
            self.skipped += 1
        self.latest = (message, source)

    def dismiss(self, device, public_id=None, *, include_calls=False):
        """Withdraw queued notifications, including retries. Leave visible overlays alone."""
        def matches(item):
            if not item or not item[1]:
                return False
            sender, number = item[1]
            if number is None:
                return sender == device and include_calls
            return sender == device and (public_id is None or public_id == number)

        if matches(self.latest):
            self.latest, self.more = None, 0
        if matches(self.message):
            self.message = None
        self.urgent = [item for item in self.urgent if not matches(item)]

    def busy(self):
        return self.proc is not None or bool(self.urgent) or self.latest is not None

    def discard_pending(self):
        """Queued strings have already been formatted with the old privacy setting."""
        self.skipped += len(self.urgent) + int(self.latest is not None)
        self.urgent.clear()
        self.more, self.latest = 0, None
        # An in-flight command may report KeyInUse. Don't retry its old text.
        self.message = None

    def stop(self):
        self.discard_pending()
        if self.proc is not None:
            try:
                self.proc.wait(timeout=.5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
            self.poll()

    def poll(self):
        """Reap the message showing, start the next. The error to report, or None."""
        error = None
        if self.proc is not None:
            if self.proc.poll() is None:
                return None
            result = vrcmd_result(self.proc)
            message = self.message
            self.proc, self.message = None, None
            if result == "busy" and message is None:
                self.skipped += 1
            elif result == "busy":
                self.urgent.insert(0, message)  # taken by another message: same turn, next time
                self.wait_until = self.clock() + self.RETRY
            elif result == "failed":
                error = "SteamVR couldn't show a notification. Is SteamVR running?"
            else:
                self.shown += 1
        if self.clock() < self.wait_until:
            return error
        if self.urgent:
            message, source = self.urgent.pop(0)
        elif self.latest is not None:
            suffix = f" (+{self.more} more)" if self.more else ""
            message, source = self.latest
            message = clip(message, self.LIMIT - len(suffix)) + suffix
            self.latest, self.more = None, 0
        else:
            return error
        message = clip(message, self.LIMIT)
        try:
            self.proc, self.message = self.start(message), (message, source)
        except OSError:
            error = "SteamVR couldn't show a notification. Is SteamVR running?"
        return error


# ---- on the Frame: config, state, headset ------------------------------------------

def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(f"{path.name}.{os.getpid()}")
    try:
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


@contextlib.contextmanager
def changing_config():
    """One change of the settings at a time. Each reads them first, and mustn't undo another's."""
    import fcntl
    CONFIG.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(CONFIG.with_name("phone.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def read_config():
    try:
        c = json.loads(CONFIG.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"enabled": False, "privacy": "app"}
    except (OSError, ValueError):
        c = None
    if not isinstance(c, dict) or c.get("privacy") not in PRIVACY or not isinstance(c.get("enabled"), bool):
        return {"enabled": False, "privacy": "app", "privacyUnavailable": True}
    config = {"enabled": c["enabled"], "privacy": c["privacy"]}
    if "privacyRevision" in c:
        rev = c["privacyRevision"]
        if not isinstance(rev, str) or not re.fullmatch(r"[0-9a-f]{32}", rev):
            return {"enabled": False, "privacy": "app", "privacyUnavailable": True}
        config["privacyRevision"] = rev
    elif c["privacy"] == "full":
        # Older Android helpers replace this file on every save. Never
        # promote their unversioned request when rewriting another setting.
        config.update(privacy="app", legacyPrivacy=True)
    return config


def check_enable(config, body):
    if config.get("privacyUnavailable"):
        raise RuntimeError("Can’t read phone settings. Check storage on the Frame and try again.")
    expected = body.get("privacyRevision")
    if expected is not None and expected != config.get("privacyRevision", "initial"):
        raise RuntimeError(PRIVACY_CHANGED)


def change_settings(body, *, iphone_config=None):
    """Both transports share this lock and revision, including same-value confirmations."""
    action = body["action"]
    with changing_config():
        config = read_config()
        if action == "disable" and iphone_config is not None:
            # Turning off must still work if the shared file cannot be read.
            write_json(iphone_config, {"enabled": False})
            return None
        if action == "enable":
            check_enable(config, body)
            config["privacy"] = "app"
        elif action == "options":
            if config.get("privacyUnavailable"):
                raise RuntimeError("Can’t read phone settings. Check storage on the Frame and try again.")
            if body["privacy"] == "full":
                expected = body.get("privacyRevision")
                enabled = config["enabled"] if iphone_config is None else read_json(iphone_config).get("enabled")
                if enabled is not True or not expected or expected != config.get("privacyRevision"):
                    raise RuntimeError(PRIVACY_CHANGED)
            config["privacy"] = body["privacy"]
        if iphone_config is None and action != "options":
            config["enabled"] = action == "enable"
        revision = secrets.token_hex(16)
        write_json(CONFIG, {"enabled": config["enabled"], "privacy": config["privacy"], "privacyRevision": revision})
        if iphone_config is not None and action == "enable":
            write_json(iphone_config, {"enabled": True})
        return revision


def checked_status(result, revision):
    # A status read can race a second window. Never give the original action
    # the authority of the intervening write, even when both chose app-only.
    if revision and result.get("privacyRevision") != revision:
        raise RuntimeError(PRIVACY_CHANGED)
    return result


def start_vrcmd(message):
    """Show one message in the headset; vrcmd exits once it has gone (see Display)."""
    return subprocess.Popen([VRCMD, "--notify", message], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")


def vrcmd_result(proc):
    """"shown", "busy" (another message holds SteamVR's notification slot) or "failed"."""
    out = proc.communicate()[0] or ""
    if "KeyInUse" in out:
        return "busy"
    return "shown" if proc.returncode == 0 and "succeeded" in out else "failed"


def show(message, tries=8):
    """One message in the headset, waiting for the slot if another holds it. Errors never
    repeat the message (it may be private)."""
    for _ in range(tries):
        try:
            result = vrcmd_result(start_vrcmd(message))
        except OSError:
            result = "failed"
        if result != "busy":
            break
        time.sleep(Display.RETRY)
    if result != "shown":
        raise RuntimeError("SteamVR couldn't show a notification. Is SteamVR running?")


def worker_running():
    import fcntl  # the Frame's Linux only, like the rest of the worker
    try:
        f = open(STATE / "worker.lock")
    except FileNotFoundError:
        return False  # never turned on
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        return False


def spawn_worker():
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--watch"], cwd=str(Path.home()),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


def start_kdeconnect():
    with contextlib.redirect_stdout(sys.stderr), agent.daemon_lock():  # stdout is our one JSON answer
        agent.start_daemon()


def serving():
    """KDE Connect is up, and what answers on its port is KDE Connect and not an Android app."""
    return agent.listening() and not agent.port_holder()


def close_android_app(wait=10):
    """Close KDE Connect for Android on the Frame, in whichever Lepton container runs it. The app
    and its data stay installed. Lepton stops forwarding the port a moment later."""
    if agent.port_holder() != "android":
        return
    try:
        names = subprocess.run(["podman", "ps", "--format", "{{.Names}}"], capture_output=True, text=True,
                               timeout=20, check=True).stdout.split()
        candidates = [name for name in names if re.fullmatch(r"lepton[A-Za-z0-9_.-]*", name)]
        if agent.port_holder() != "android":
            return
        if len(candidates) != 1:
            raise RuntimeError("Close KDE Connect for Android on the Frame. Couldn't tell which Android instance has it open.")
        subprocess.run(["podman", "exec", candidates[0], "/system/bin/sh", "-c", f"am force-stop {agent.ANDROID_APP}"],
                       capture_output=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass  # reported below if it's still there
    end = time.monotonic() + wait
    while agent.port_holder() == "android":
        if time.monotonic() > end:
            raise RuntimeError("KDE Connect for Android is still open on the Frame. Close its window there, "
                               "or restart the headset.")
        time.sleep(0.5)


def watch(call=None, start=None, monitor=None):
    """The worker: one per user, holding KDE Connect in use until phone notifications are off."""
    import fcntl
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(STATE / "worker.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # already running
        with agent.holding_daemon():
            forward(call or worker_call, Display(start), monitor or MONITOR)


def icon_folder():
    """Where KDE Connect 24.02 keeps phone notification icons: QDir::temp()/kdeconnect_$USER."""
    return Path(os.environ.get("TMPDIR") or "/tmp") / f"kdeconnect_{os.environ.get('USER', '')}"


class IconKeeper:
    """Puts back, empty, each icon file KDE Connect deletes, so it can't crash on it.

    KDE Connect 24.02 downloads a notification's icon to a file named after the icon's hash,
    remembering the download in a list until the notification waiting for it hears that it
    finished. If no notification is waiting any more (the phone dropped off Wi-Fi or cancelled
    it meanwhile), the finished download is freed but stays in the list. If it failed, its
    file is deleted, and the next notification with that icon (the phone sends them all again
    when it reconnects) uses the freed download and kdeconnectd crashes (SIGSEGV, reproduced on
    a real Frame on 21 Dec 2026). KDE Connect checks the list only when the file is missing,
    so keeping the file there avoids it. The icon then shows as blank in KDE's own popups,
    which the headset doesn't use. Fixed upstream after 24.02 (kdeconnect-kde 5d8bbef4).
    """
    IN_DELETE = 0x200

    def __init__(self, folder):
        import ctypes  # Linux only, like the rest of the worker
        self.folder = folder
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        libc = ctypes.CDLL(None, use_errno=True)
        self.fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0 or libc.inotify_add_watch(self.fd, os.fsencode(folder), self.IN_DELETE) < 0:
            error = ctypes.get_errno()
            if self.fd >= 0:
                os.close(self.fd)
            raise OSError(error, f"can't watch {folder}: {os.strerror(error)}")

    def fileno(self):
        return self.fd

    def close(self):
        os.close(self.fd)

    def read(self):
        """Put back what was deleted since the last call. Returns the names put back."""
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return []
        back, at = [], 0
        while at + 16 <= len(data):
            mask, size = struct.unpack_from("=4xI4xI", data, at)
            name = os.fsdecode(data[at + 16:at + 16 + size].rstrip(b"\0"))
            at += 16 + size
            if mask & self.IN_DELETE and name and not name.startswith("."):
                try:
                    os.close(os.open(self.folder / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                except FileExistsError:
                    continue
                back.append(name)
        return back


def forward(call, display, monitor):
    fwd = Forwarder(call)
    state, written, restarts = {"shown": 0, "skipped": 0, "restarts": 0, "error": None}, [0.0], [0]
    try:
        icons = IconKeeper(icon_folder())
    except (OSError, AttributeError):  # AttributeError: a libc without inotify (not the Frame's)
        icons = None

    def save(error=..., force=False):
        """Counts and the last error (never content); written when they change, else every BEAT."""
        new = {"shown": display.shown, "skipped": display.skipped, "restarts": restarts[0],
               "error": state["error"] if error is ... else error}
        now = time.time()
        if force or new != state or now - written[0] >= BEAT:
            write_json(STATE / "state.json", {"heartbeat": now, **new})
            written[0] = now
        state.update(new)

    save(None, force=True)
    running = False  # KDE Connect was up: if it's down now, it stopped under us (crashed)
    try:
        while True:
            config = read_config()
            if not config["enabled"]:
                display.stop()
                save(force=True)
                return
            if config["privacy"] != fwd.privacy:
                display.discard_pending()
            fwd.privacy = config["privacy"]
            try:
                if running and not serving():
                    restarts[0] += 1
                    display.discard_pending()
                    fwd.forget_notifications()
                running = False
                start_kdeconnect()
                running = True
                for device in paired(call):
                    restrict_plugins(call, device)
                proc = subprocess.Popen(monitor, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, env=agent.bus_env())
            except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                save(str(e))
                time.sleep(TICK)
                continue
            save(None)
            try:
                ended = pump(proc, fwd, display, call, save, icons)
            finally:
                proc.kill()
                proc.wait()
                proc.stdout.close()
            if ended:
                time.sleep(1)  # dbus-monitor exited: start it again, not in a tight loop
    finally:
        if icons:
            icons.close()


def pump(proc, fwd, display, call, save, icons=None):
    """Feed dbus-monitor's output to the Forwarder and its messages to the Display, and keep
    the IconKeeper going. True if dbus-monitor ended; False to restart KDE Connect or stop
    (checked every TICK seconds)."""
    def refresh_settings():
        config = read_config()
        if not config["enabled"] or config["privacy"] != fwd.privacy:
            display.discard_pending()
            fwd.privacy = config["privacy"]
            save()
        return config["enabled"]

    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ)
    if icons:
        sel.register(icons, selectors.EVENT_READ)
    buf, held, checked = b"", [], time.monotonic()
    try:
        while True:
            # A message is complete once the next starts, or output pauses.
            ended, events = False, sel.select(0.2 if held or display.busy() else TICK)
            awaiting_argument = False
            if icons and any(key.fileobj is icons for key, _ in events):
                icons.read()
            if any(key.fileobj is proc.stdout for key, _ in events):
                chunk = os.read(proc.stdout.fileno(), 65536)
                ended = not chunk
                *done, buf = (buf + chunk).split(b"\n")
                held += [line.decode("utf-8", "replace") for line in done]
                starts = [i for i, line in enumerate(held) if line and not line[0].isspace()]
                cut = len(held) if ended else (starts[-1] if starts else 0)
            else:
                cut = 0
            header = _HEADER.fullmatch(held[cut]) if cut < len(held) else None
            if header and header[3] in ("notificationRemoved", "reachableChanged", "allNotificationsRemoved",
                                        "pairStateChanged"):
                awaiting_argument = header[3] != "allNotificationsRemoved" and cut + 1 == len(held)
                if not awaiting_argument:
                    cut = len(held)
            elif not events and not buf:
                cut = len(held)
            ready, held = held[:cut], held[cut:]
            # An action can change the setting while we're waiting on D-Bus
            # or while a previous SteamVR overlay owns the notification slot.
            if ready and not refresh_settings():
                return False
            for sig in parse_monitor(ready):
                deliver(sig, fwd, display, call, save)
            if display.busy() and not (awaiting_argument or buf):
                shown = display.shown
                with changing_config():
                    if not refresh_settings():
                        return False
                    pending = not ended and any(key.fileobj is proc.stdout for key, _ in sel.select(0))
                    error = None if pending else display.poll()
                if error or display.shown != shown:
                    save(error)
            if ended:
                return True
            if time.monotonic() - checked >= TICK:
                checked = time.monotonic()
                config = read_config()
                if not config["enabled"] or not serving():
                    return False
                save()
    finally:
        sel.close()


def deliver(sig, fwd, display, call, save):
    sig = as_update(sig)
    path, interface, member, args = sig
    try:
        m = DEVICE_PATH.fullmatch(path)
        if m and interface == DEV:
            if member == "pairStateChanged" and args == (3,):
                restrict_plugins(call, m[1])
            elif (member == "reachableChanged" and args == (False,)) or (member == "pairStateChanged" and args):
                display.dismiss(m[1], include_calls=True)
                fwd.forget_notifications(m[1])
        if m and interface == NOTIFICATIONS:
            if member == "notificationRemoved" and len(args) == 1 and isinstance(args[0], str):
                display.dismiss(m[1], args[0])
                fwd.forget_notifications(m[1], args[0])
            elif member == "allNotificationsRemoved":
                display.dismiss(m[1])
                fwd.forget_notifications(m[1])
        for urgent, message in fwd.handle(*sig):
            source = None
            if interface == NOTIFICATIONS:
                source = (m[1], args[0])
            elif interface == TELEPHONY:
                source = (m[1], None)
            display.add(urgent, message, source)
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        save(str(e))


# ---- the CLI ----------------------------------------------------------------------

def status(call=None):
    config, state = read_config(), read_json(STATE / "state.json")
    out = {**config, "worker": worker_running(), "daemon": False, "name": None, "pairingRequests": [], "phones": [],
           "shown": state.get("shown", 0), "skipped": state.get("skipped", 0),
           "restarts": state.get("restarts", 0), "error": None, "blockedBy": None}
    if not config["enabled"]:
        return out  # The worker retains its last delivery error after shutdown.
    out["error"] = state.get("error")
    if not out["worker"]:
        spawn_worker()  # re-arm after a headset restart
        out["worker"] = True
    else:
        beat = state.get("heartbeat")
        if not isinstance(beat, (int, float)) or time.time() - beat > STALE:
            out["error"] = "The phone notifications worker isn't responding. Turn it off and on again."
    out.update(snapshot(call or agent.dbus))
    if not out["daemon"]:
        out["blockedBy"] = agent.port_holder()
        if out["blockedBy"]:
            out["error"] = str(agent.PortTaken(out["blockedBy"]))
    return out


def rollback_launch(proc, clients):
    """Release only this attempt's process, unless another client took it over."""
    # watch() takes the worker lock before the client lock. Check it first;
    # the exclusive client lock below protects against later arrivals.
    if worker_running():
        return

    def stop():
        if proc.poll() is not None or read_config()["enabled"]:
            return
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)

    agent.stop_if_unused(clients, stop)


@contextlib.contextmanager
def prepared_launch():
    # Reserve the descriptor before starting anything. Take the client lock
    # only on rollback, after releasing the setup daemon lock.
    with open(agent.BASE / "clients.lock", "a") as clients:
        launched = []
        try:
            yield launched.append
        except BaseException as failure:
            if launched:
                try:
                    rollback_launch(launched[0], clients)
                except (OSError, subprocess.SubprocessError) as cleanup:
                    raise failure from cleanup
            raise


def command(body, call=None):
    body = validate(body)
    call = call or agent.dbus
    action = body["action"]
    if action == "status":
        return status(call)
    if action == "enable":
        agent.BASE.mkdir(parents=True, exist_ok=True)
        folder = os.path.expanduser(body["folder"])  # the server names it "~/..."
        try:
            with contextlib.redirect_stdout(sys.stderr), prepared_launch() as record, agent.daemon_lock():
                # Reject stale requests before setup. Never hold phone.lock
                # across installation or startup; recheck it at commit.
                check_enable(read_config(), body)
                try:
                    agent.ensure_daemon(folder, body["packages"], on_launch=record)
                except agent.PortTaken:
                    pass  # status explains what to close, then the worker starts it
                revision = change_settings(body)
        except agent.NeedPackages:
            raise RuntimeError("KDE Connect isn't on the Frame yet. Try again.") from None
        finally:
            agent.tidy_incoming(folder)
        return checked_status(status(call), revision)
    if action in ("disable", "options"):
        revision = change_settings(body)
        return checked_status(status(call), revision)
    if action == "test":
        show("Frame Control: phone notifications are on")
        return status(call)
    if not read_config()["enabled"]:
        raise ValueError("Turn on phone notifications first")
    if action == "closeapp":
        close_android_app()
    elif action == "accept":
        accept(call, body["device"], body["key"])
    else:
        {"reject": reject, "unpair": unpair, "ring": ring}[action](call, body["device"])
    return status(call)


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["--watch"]:
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, lambda *_: sys.exit(0))
        watch()
    else:
        try:
            print(json.dumps(command(json.loads(sys.argv[1]))))
        except Exception as e:
            print(json.dumps({"error": str(e)}))
            sys.exit(1)
