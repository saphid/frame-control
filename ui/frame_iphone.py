"""iPhone notifications in the headset. Frame Control's server runs this ON the Frame.

An iPhone shares its notifications with a paired Bluetooth LE accessory (Apple's
Notification Center Service, ANCS), with no app on the iPhone. The Bluetooth side is
adapted from Frame Notify's helper (ui/vendor/frame-notify-*, MIT): it pairs, connects and
reads the notifications. A detached worker (--watch) runs that helper, answers this file's
CLI over a private socket, and shows each notification with SteamVR's `vrcmd --notify`
through frame_phone's Display. Off unless turned on; see docs/phone-notifications.md.

What a notification says is never written to disk or logged. The helper keeps the paired
iPhone's name and address, and hashes of what it already sent, so nothing shows twice.

CLI: frame_iphone.py '<json>' (see validate); prints one JSON object, or
{"error": ...} and exits 1. frame_iphone.py --watch runs the worker.
This file needs only the standard library. The helper needs dbus-python and PyGObject,
which SteamOS on the Frame includes.
"""
import contextlib
import json
import os
import re
import selectors
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import frame_phone as phone

HELPER = Path(__file__).resolve().parent / "vendor/frame-notify-129a9ca/ancs_bridge.py"
CONFIG = Path.home() / ".config/frame-control/iphone.json"
STATE = Path.home() / ".local/state/frame-control/iphone"

# Use distinct names so older workers and helpers reject actions with IDs
# instead of treating them as bare pair, retry or power commands.
RECOVERY_ACTIONS = ("start_pairing", "retry_connection", "power_on_adapter")
ACTIONS = ("status", "enable", "disable", "options", *RECOVERY_ACTIONS, "pair_unlisted", "remove_listed",
           "confirm", "reject", "cancel_attempt", "dismiss", "forget")
ADDRESS = re.compile(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}")
CALLS = "com.apple.mobilephone"
MAX_LINE = 65536
RESTART = 5  # seconds before starting a helper that stopped
BLOCKED = "auto-start-blocked"  # empty fallback marker in the private runtime directory
OTHER_APP = ("Frame Notify is running on the Frame and already uses the iPhone's Bluetooth connection. "
             "Stop it before turning this on.")


def validate(body):
    """The request as this file acts on it; ValueError for anything else."""
    # A bound CLI cancellation must also fail closed on an older worker that
    # would accept "cancel" and strip the attempt before sending to its helper.
    if isinstance(body, dict) and body.get("action") == "cancel":
        body = {**body, "action": "cancel_attempt"}
    if not isinstance(body, dict) or body.get("action") not in ACTIONS:
        raise ValueError(f"Choose {', '.join(ACTIONS[:-1])} or {ACTIONS[-1]}")
    out = {"action": body["action"]}
    if out["action"] in RECOVERY_ACTIONS:
        if not isinstance(body.get("action_id"), str) or not re.fullmatch(r"[0-9a-f]{32}", body["action_id"]):
            raise ValueError("Check the current iPhone status and try again.")
        out["action_id"] = body["action_id"]
    if out["action"] in ("cancel_attempt", "pair_unlisted", "remove_listed"):
        if not isinstance(body.get("attempt"), str) or not re.fullmatch(r"[0-9a-f]{32}", body["attempt"]):
            raise ValueError("Check the current pairing request.")
        out["attempt"] = body["attempt"]
    if out["action"] in ("pair_unlisted", "remove_listed"):
        if not isinstance(body.get("list_id"), str) or not re.fullmatch(r"[0-9a-f]{32}", body["list_id"]):
            raise ValueError("Check the current list of paired phones.")
        out["list_id"] = body["list_id"]
    if out["action"] in ("enable", "options"):
        out.update(phone.privacy_fields(body))
    if out["action"] in ("remove_listed", "forget") or (out["action"] in RECOVERY_ACTIONS and "address" in body):
        if not isinstance(body.get("address"), str) or not ADDRESS.fullmatch(body["address"]):
            raise ValueError("Choose a phone")
        out["address"] = body["address"]
    if out["action"] in ("confirm", "reject"):
        if not isinstance(body.get("prompt"), str) or not re.fullmatch(r"[0-9a-f]{32}", body["prompt"]):
            raise ValueError("Wait for a new pairing request and check your iPhone.")
        out["prompt"] = body["prompt"]
    if out["action"] == "confirm":
        if not isinstance(body.get("code"), str) or not re.fullmatch(r"[0-9]{6}", body["code"]):
            raise ValueError("Wait for the code and compare it with your iPhone.")
        out["code"] = body["code"]
    return out


# ---- settings, sockets -------------------------------------------------------------

def read_config():
    """On or off is the iPhone's own; what a message may show is one choice for every phone."""
    return {**phone.read_config(), "enabled": phone.read_json(CONFIG).get("enabled") is True}


def runtime_dir():
    return Path(f"/run/user/{os.getuid()}")


def sockets():
    """Our own folder for the helper's socket and ours: in memory, this user's only."""
    folder = runtime_dir() / "frame-control-iphone"
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder


def answers(path):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(1)
        try:
            s.connect(str(path))
            return True
        except OSError:
            return False


def ask(request, timeout=5):
    """The worker's answer to one request, or None if it isn't running."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        try:
            s.connect(str(sockets() / "control.sock"))
            s.sendall(json.dumps(request).encode() + b"\n")
            return json.loads(read_line(s))
        except (OSError, ValueError):
            return None


def read_line(connection):
    data = b""
    while b"\n" not in data and len(data) <= MAX_LINE:
        chunk = connection.recv(8192)
        if not chunk:
            break
        data += chunk
    return data.partition(b"\n")[0]


def listen(path):
    path.unlink(missing_ok=True)  # left by a worker that was killed; only one runs (worker.lock)
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(path))
    s.listen(16)
    return s


# ---- one notification as a headset message -------------------------------------------

def message(event, privacy):
    """(urgent, text) for the helper's notification event. Calls are urgent, as on Android."""
    def text(name):
        value = event.get(name)
        return value.strip() if isinstance(value, str) else ""

    app, title, body = text("app") or "iPhone", text("title"), text("message")
    urgent = event.get("app_id") == CALLS
    if privacy != "full":
        return urgent, f"Notification from {app}"
    # The helper repeats the app as a missing title, and the title as a missing message.
    parts = [title if title != app else "", body if body not in (title, app) else ""]
    said = " — ".join(p for p in parts if p)
    return urgent, f"{app}: {said}" if said else app


# ---- the worker ----------------------------------------------------------------------

class Worker:
    def __init__(self, display, command=None, folder=None):
        self.display, self.command, self.folder = display, command, folder or sockets()
        self.state, self.error, self.privacy = {"state": "starting"}, None, "app"
        self.helper, self.buffer, self.restart_at = None, b"", 0.0
        self.fatal = None

    # -- the helper --

    def start_helper(self):
        if self.state.get("reason") == "unsaved":
            return
        if (self.folder / BLOCKED).exists():
            self.state = {"state": "blocked", "reason": "unsaved"}
            self.restart_at = float("inf")
            return
        if answers(runtime_dir() / "frame-notify.sock"):
            self.state, self.error = {"state": "starting"}, OTHER_APP
            self.restart_at = time.monotonic() + RESTART
            return
        STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Its folders become ours. Its log says only what happened, but there's no need to keep it.
        env = {**os.environ, "XDG_RUNTIME_DIR": str(self.folder), "XDG_STATE_HOME": str(STATE)}
        self.buffer, self.fatal = b"", None
        self.helper = subprocess.Popen(self.command or [sys.executable, str(HELPER), "--service"], env=env,
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        os.set_blocking(self.helper.stdout.fileno(), False)
        self.error = None

    def send(self, command, **fields):
        try:
            self.helper.stdin.write(json.dumps({"command": command, **fields}).encode() + b"\n")
            self.helper.stdin.flush()
        except (AttributeError, OSError):
            raise RuntimeError("The iPhone helper isn't running yet. Try again in a few seconds.") from None

    def stop_helper(self):
        """Let it put the Bluetooth pairing settings back before it goes."""
        helper, self.helper = self.helper, None
        if helper is None:
            return
        with contextlib.suppress(OSError):
            helper.stdin.close()  # its cue to stop
        for end in (None, helper.terminate, helper.kill):
            if end:
                end()
            try:
                helper.wait(5)
                break
            except subprocess.TimeoutExpired:
                continue
        helper.stdout.close()

    def read_helper(self):
        """Its events since the last call. False once it has stopped."""
        try:
            chunk = os.read(self.helper.stdout.fileno(), MAX_LINE)
        except BlockingIOError:
            return True
        *lines, self.buffer = (self.buffer + chunk).split(b"\n")
        for line in lines:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("event") == "fatal":
                self.fatal = "The Frame's Bluetooth helper couldn't start."
            elif event.get("event") == "state":
                previous = self.state
                self.state = {k: v for k, v in event.items() if k != "event" and isinstance(v, str)}
                # Only one phone or pairing prompt can own this display at a time.
                if any(previous.get(k) != self.state.get(k) for k in ("session", "prompt", "address")):
                    self.display.discard_pending()
                if self.state.get("reason") == "unsaved":
                    # The saved identity cannot be trusted. If even the app
                    # config is read-only, block auto-start for this login.
                    try:
                        phone.write_json(CONFIG, {"enabled": False, "removal_failed": True})
                    except OSError:
                        with contextlib.suppress(OSError):
                            (self.folder / BLOCKED).touch(mode=0o600)
                elif self.state["state"] == "unpaired" and previous["state"] == "forgetting":
                    with contextlib.suppress(OSError):
                        (self.folder / BLOCKED).unlink(missing_ok=True)
                if (self.state["state"] == "pair_confirm" and self.state.get("code")
                        and self.state.get("prompt") != previous.get("prompt")):
                    self.display.add(True, f"iPhone pairing code: {self.state.get('code')}. "
                                           "If the iPhone shows the same code, confirm it in Frame Control.")
        if chunk:
            return True
        self.stop_helper()
        self.display.discard_pending()
        if self.state.get("reason") == "unsaved":
            self.restart_at = float("inf")
            self.error = "The helper stopped. Remove the iPhone in Bluetooth settings now."
            return False
        self.state, self.error = {"state": "starting"}, self.fatal or "The iPhone helper stopped. Starting it again."
        self.restart_at = time.monotonic() + (30 if self.fatal else RESTART)
        return False

    # -- requests --

    def notified(self, connection):
        try:
            event = json.loads(read_line(connection))
        except (OSError, ValueError):
            return
        if (isinstance(event, dict) and event.get("type") == "notification"
                and self.state["state"] in ("connected", "pair_done") and event.get("session")
                and event["session"] == self.state.get("session")):
            self.display.add(*message(event, self.privacy))

    def answer(self, connection):
        try:
            request = json.loads(read_line(connection))
            reply = self.handle(request)
        except (ValueError, KeyError, TypeError, RuntimeError) as e:
            reply = {"error": str(e)}
        except OSError:
            return
        with contextlib.suppress(OSError):
            connection.sendall(json.dumps(reply).encode() + b"\n")

    def handle(self, request):
        if request["action"] == "status":
            return {**self.state, "shown": self.display.shown, "skipped": self.display.skipped, "error": self.error}
        request = validate(request)
        action = request["action"]
        if action in RECOVERY_ACTIONS and (request["action_id"] != self.state.get(action + "_id")
                or request.get("address") != self.state.get("address")):
            raise ValueError("The iPhone status changed. Check it and try again.")
        if action in ("pair_unlisted", "remove_listed"):
            if (self.state["state"] != "pair_conflict" or request["attempt"] != self.state.get("attempt")
                    or request["list_id"] != self.state.get("list_id")):
                raise ValueError("Pairing changed. Check the current list of paired phones.")
            if action == "remove_listed" and not any(
                    request["address"].upper() == self.state.get(f"address{i}", "").upper() for i in (1, 2, 3)):
                raise ValueError("Choose a phone from the current list.")
        if action == "cancel_attempt" and (request["attempt"] != self.state.get("attempt")
                or self.state["state"] not in ("pair_conflict", "pair_open", "pair_confirm", "pair_wait", "pair_verify")):
            raise ValueError("Pairing changed. Check the current request before cancelling.")
        if self.state.get("reason") == "unsaved" and action != "forget":
            raise ValueError("Remove the iPhone in Bluetooth settings now.")
        if action in ("confirm", "reject") and (self.state["state"] != "pair_confirm"
                or request["prompt"] != self.state.get("prompt")
                or (action == "confirm" and request["code"] != self.state.get("code"))):
            raise ValueError("The code changed. Compare the new one with your iPhone.")
        if action == "forget" and (self.state["state"] not in ("connected", "connecting", "needs_repair", "forget_failed")
                or request["address"].upper() != self.state.get("address", "").upper()):
            raise ValueError("The iPhone changed. Check the current phone and try again.")
        self.send(action, **{k: v for k, v in request.items() if k != "action"})
        if action in ("forget", "confirm", "reject", "cancel_attempt"):
            self.display.discard_pending()
        if action == "forget":
            self.state = {"state": "forgetting"}
        return {}

    # -- the loop --

    def refresh_settings(self):
        config = read_config()
        if not config["enabled"] or config["privacy"] != self.privacy:
            self.display.discard_pending()  # already worded for the old choice
        self.privacy = config["privacy"]
        return config["enabled"]

    def run(self):
        notifications, control = listen(self.folder / "frame-notify.sock"), listen(self.folder / "control.sock")
        sel = selectors.DefaultSelector()
        try:
            sel.register(notifications, selectors.EVENT_READ, self.notified)
            sel.register(control, selectors.EVENT_READ, self.answer)
            while self.refresh_settings():
                if self.helper is None and time.monotonic() >= self.restart_at:
                    self.start_helper()
                    if self.helper:
                        sel.register(self.helper.stdout, selectors.EVENT_READ)
                for key, _ in sel.select(0.2 if self.display.busy() else 1):
                    if key.data:
                        connection = key.fileobj.accept()[0]
                        with connection:
                            connection.settimeout(2)
                            self.refresh_settings()
                            key.data(connection)
                    else:
                        out = key.fileobj
                        if not self.read_helper():
                            sel.unregister(out)
                if self.display.busy():
                    with phone.changing_config():  # the wording can't change between here and vrcmd
                        if not self.refresh_settings():
                            break
                        shown, error = self.display.shown, self.display.poll()
                    if error:
                        self.error = error
                    elif self.display.shown != shown and self.helper:
                        self.error = None
        finally:
            self.stop_helper()
            self.display.stop()
            sel.close()
            for s, name in ((notifications, "frame-notify.sock"), (control, "control.sock")):
                s.close()
                (self.folder / name).unlink(missing_ok=True)


def watch(command=None, start=None):
    """One worker per user, until iPhone notifications are off."""
    import fcntl
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(STATE / "worker.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # already running
        Worker(phone.Display(start), command).run()


def spawn_worker():
    subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--watch"], cwd=str(Path.home()),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     start_new_session=True, close_fds=True)


# ---- the CLI ---------------------------------------------------------------------------

def status():
    out = {**read_config(), "state": "off", "error": None}
    if not out["enabled"]:
        if phone.read_json(CONFIG).get("removal_failed"):
            out["error"] = "Notifications turned off. Remove the iPhone in Bluetooth settings before turning them on again."
        return out  # nothing about iPhones runs while it's off
    answer = ask({"action": "status"})
    if answer is None:
        spawn_worker()  # turned on just now, or the headset restarted
        answer = {"state": "starting"}
    if answer.get("state") == "pair_conflict":
        answer["old"] = [{"name": answer.get(f"name{i}", ""), "address": answer[f"address{i}"]}
                         for i in (1, 2, 3) if answer.get(f"address{i}")]
    return {**out, **answer}


def command(body):
    body = validate(body)
    action = body["action"]
    if action == "enable":
        if not read_config()["enabled"] and answers(runtime_dir() / "frame-notify.sock"):
            raise RuntimeError(OTHER_APP)
    if action in ("enable", "disable", "options"):
        revision = phone.change_settings(body, iphone_config=CONFIG)
        if action == "disable":
            (runtime_dir() / "frame-control-iphone" / BLOCKED).unlink(missing_ok=True)
        return phone.checked_status(status(), revision)
    elif action != "status":
        if not read_config()["enabled"]:
            raise ValueError("Turn on iPhone notifications first")
        answer = ask(body)
        if answer is None:
            raise RuntimeError("iPhone notifications are still starting. Try again in a few seconds.")
        if answer.get("error"):
            raise RuntimeError(answer["error"])
        time.sleep(0.5)  # so the answer shows what it led to
    return status()


if __name__ == "__main__":
    os.umask(0o077)
    if sys.argv[1:] == ["--watch"]:
        for number in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(number, lambda *_: sys.exit(0))
        watch()
    else:
        try:
            print(json.dumps(command(json.loads(sys.argv[1]))))
        except Exception as e:
            print(json.dumps({"error": str(e)}))
            sys.exit(1)
