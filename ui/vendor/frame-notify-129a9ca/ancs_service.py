"""Frame Control adaptation of Frame Notify's Bluetooth helper (see README.md).

Frame Control starts it with `ancs_bridge.py --service`.
It talks to its parent with one JSON object per line, every value a string:

  stdout (events)   {"event":"hello","version":"5"}
                    {"event":"state","state":<state>, ...fields}    the current state, in full
                    {"event":"fatal","message":...}                 then it exits

  stdin (commands)  {"command":"start_pairing","action_id":"<id>"}
                    {"command":"retry_connection","action_id":"<id>","address":"AA:BB:CC:DD:EE:FF"}
                    {"command":"power_on_adapter","action_id":"<id>"}
                    {"command":"pair_unlisted","attempt":"<id>","list_id":"<id>"}
                    {"command":"cancel_attempt","attempt":"<id>"}
                    {"command":"confirm","prompt":"<id>","code":"<six digits>"}
                    {"command":"reject","prompt":"<id>"}
                    {"command":"forget","address":"AA:BB:CC:DD:EE:FF"}
                    dismiss  status  quit  and
                    {"command":"remove_listed","attempt":"<id>","list_id":"<id>","address":"AA:BB:CC:DD:EE:FF"}
                    {"command":"clear_notifications","ids":"ancs-<key>,ancs-<key>"}   clear on the
                    iPhone what the Frame has cleared (ids as the notifications were sent)

Pair, Retry and Power require the offered command, action_id and address (when present).
Live pairing states carry one attempt ID from conflict discovery through verification.
States, in the order a phone normally goes through them:

  no_bluetooth      reason = no_bluez | no_adapter | ambiguous | powered_off | no_le, detail
  unpaired          no phone is paired yet
  connecting        phone, address, detail   looking for the paired phone
  connected         phone, address, session  listening for notifications
  forget_failed     phone, address, reason   forwarding stopped, removal needs a retry
  needs_repair      phone, address, reason = not_allowed | no_ancs | not_paired, detail
  pair_conflict     list_id, count, name1/address1 ... name3/address3   paired phones that may be in the way
  pair_open         seconds, name, detail    the pairing window is open; the phone taps "Frame"
  pair_confirm      phone, code, prompt, seconds     compare the code with the one on the phone
  pair_wait         waiting for the accepted phone to finish pairing
  pair_verify       phone, address           paired; checking for a notification-capable link
  pair_done         phone, address, ancs = yes | no, session while listening (stays until "dismiss")
  pair_failed       reason = timeout | classic_only | advertising | agent | unverified | conflicts |
                             remove_failed | error, detail, phone
                                                             (stays until "dismiss")

The phone that completed pairing is remembered in phone.json in Frame Notify's state directory, so
the next start connects to it without asking. The keys of the notifications already sent to the
Frame are kept in seen_notifications.json beside it. Human-readable log lines go to stderr.
"""

import json
import os
import re
import signal
import sys
import uuid

from ancs_bridge import (ADAPTER, ADDRESS_PATTERN, BLUEZ, DEVICE, OBJECT_MANAGER, PROPERTIES, AdapterProblem,
                         Bridge, ID_PREFIX, PairSession, pick_adapter)
from ancs_protocol import SeenNotifications

PROTOCOL_VERSION = "5"
BRIDGE_RESTART_SECONDS = 5
PERMISSION_RETRY_SECONDS = 15
REPAIR_AFTER_SECONDS = 30
POWER_ON_SETTLE_SECONDS = 2
MAXIMUM_LINE_BYTES = 65536
MAXIMUM_CONFLICTS = 3
MAXIMUM_CLEARED = 200
SEEN_FILE = "seen_notifications.json"
RECOVERY_COMMANDS = ("start_pairing", "retry_connection", "power_on_adapter")
COMMANDS = (*RECOVERY_COMMANDS, "pair_unlisted", "cancel_attempt", "confirm", "reject", "remove_listed",
            "dismiss", "forget", "status", "clear_notifications", "quit")


def recovery_actions(state, reason):
    if state == "no_bluetooth":
        return ("power_on_adapter",) if reason == "powered_off" else ("retry_connection",)
    if state == "needs_repair" and reason != "not_paired":
        return ("start_pairing", "retry_connection")
    if state in ("unpaired", "connecting", "needs_repair") or (state == "pair_failed" and reason != "unsaved"):
        return ("start_pairing",)
    return ()


def state_directory(environ=None):
    """Where Frame Notify keeps its state; the same place its notification history lives."""
    environ = os.environ if environ is None else environ
    base = environ.get("XDG_STATE_HOME")
    if base:
        return os.path.join(base, "frame-notify")
    home = environ.get("HOME")
    if not home:
        raise RuntimeError("neither XDG_STATE_HOME nor HOME is set")
    return os.path.join(home, ".local", "state", "frame-notify")


class PhoneConfig:
    """The one phone this Frame listens to, stored as phone.json with user-only permissions."""

    def __init__(self, directory):
        self.directory = directory
        self.path = os.path.join(directory, "phone.json")
        # The phone directory can become unwritable independently of its parent.
        # This empty sibling keeps an old phone.json from authorizing a restart.
        self.guard = os.path.normpath(directory) + ".removing"
        self.pairing_guard = os.path.normpath(directory) + ".pairing"

    def guard_removal(self):
        os.close(os.open(self.guard, os.O_CREAT | os.O_WRONLY, 0o600))

    def guard_pairing(self, marker=b""):
        # Suspend the previous phone before approving its replacement. A
        # crash or failed save must never restore the old consent.
        fd = os.open(self.pairing_guard, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as guard:
            guard.write(marker)

    def pairing_incomplete(self):
        try:
            with open(self.pairing_guard, "rb") as guard:
                # The empty guard is created before accepting the code. It
                # proves only that setup started, not that saving failed.
                marker = guard.read(11)
                if marker in (b"", b"cancelled"):
                    return "interrupted"
                return "unverified" if marker == b"unverified" else "storage"
        except FileNotFoundError:
            return False
        except OSError:
            return "storage"  # cannot exclude an interrupted replacement

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as stream:
                data = json.load(stream)
        except (OSError, ValueError):
            return None
        address = data.get("address") if isinstance(data, dict) else None
        if not isinstance(address, str) or not ADDRESS_PATTERN.fullmatch(address):
            return None
        name = data.get("name")
        try:
            os.stat(self.guard)
            guarded = True
        except FileNotFoundError:
            guarded = False
        except OSError:
            guarded = True
        return {"address": address.upper(), "name": name if isinstance(name, str) and name else "iPhone",
                "removing": guarded or data.get("removing") is True}

    def save(self, address, name, *, removing=False):
        if not isinstance(address, str) or not ADDRESS_PATTERN.fullmatch(address):
            raise ValueError("Invalid Bluetooth address")
        os.makedirs(self.directory, mode=0o700, exist_ok=True)
        temporary = self.path + ".tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"address": address.upper(), "name": name, "removing": removing}, stream)
        os.replace(temporary, self.path)
        if not removing:
            try:
                os.remove(self.pairing_guard)
            except FileNotFoundError:
                pass

    def clear(self):
        # The phone record already says removing=True when we reach this point.
        for path in (self.guard, self.path):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass


def find_phone_devices(objects, stored_address=None):
    """Paired devices that could be in the way of a fresh LE pairing.

    That is every paired device BlueZ classes as a phone, plus the remembered phone whatever its
    class. Headphones, mice and keyboards are never included, so they can never be offered for
    removal.
    """
    found = []
    for path, interfaces in objects.items():
        props = interfaces.get(DEVICE)
        if props is None or not bool(props.get("Paired", False)):
            continue
        address = str(props.get("Address", ""))
        remembered = bool(stored_address) and address.upper() == stored_address.upper()
        if str(props.get("Icon", "")) == "phone" or remembered:
            found.append({"path": str(path), "address": address,
                          "name": str(props.get("Alias", address))})
    found.sort(key=lambda device: (device["address"].upper() != (stored_address or "").upper(),
                                   device["address"]))
    return found


class CallbackLoop:
    """Stands in for a GLib main loop: whoever would quit it calls us instead."""

    def __init__(self, callback):
        self.callback = callback

    def quit(self):
        self.callback()


class PairHooks:
    """Connects a PairSession's progress to the service."""

    def __init__(self, service):
        self.service = service

    def active(self):
        pair = self.service.pair
        return pair is not None and pair.hooks is self

    def opened(self, seconds):
        if self.active():
            self.service.on_pair_opened(seconds)

    def confirm(self, phone, code, seconds):
        if self.active():
            self.service.on_pair_confirm(phone, code, seconds)

    def prompt_expired(self):
        if self.active():
            self.service.on_pair_prompt_expired()

    def paired(self, address, alias):
        if self.active():
            self.service.on_pair_paired(address, alias)


class Service:
    def __init__(self, bus, glib, dbus, socket_path, config, emit, adapter_name=None,
                 bridge_factory=Bridge, pair_factory=PairSession):
        self.bus = bus
        self.glib = glib
        self.dbus = dbus
        self.socket_path = socket_path
        self.config = config
        self.emit = emit
        self.adapter_name = adapter_name
        self.bridge_factory = bridge_factory
        self.pair_factory = pair_factory
        self.manager = dbus.Interface(bus.get_object(BLUEZ, "/"), OBJECT_MANAGER)
        self.adapter_path = None
        self.phone = None            # {"address", "name"} of the remembered phone
        self.bridge = None
        self.pair = None
        self.attempt = None
        self.phase = None            # "conflict" while waiting for the user to choose
        self.list_id = None
        self.conflicts = []
        self.background = None       # latest state that is not part of a pairing
        self.current = None          # latest state sent to the parent
        self.offers = {}
        self.sticky = None           # a pairing result that stays on screen until dismissed
        self.repair_timer = None
        self.restart_timer = None
        self.power_timer = None
        self.power_match = None
        self.powered_off = False
        self.last_bridge_problem = None
        self.quiet_retry = False     # retrying a refused subscription without changing the screen
        self.loop = None
        # What the Frame has been sent, so a notification that was cleared there stays cleared.
        self.seen = SeenNotifications(os.path.join(config.directory, SEEN_FILE))

    # ---- state -------------------------------------------------------------------------------

    def set_state(self, state, **fields):
        """A state of the normal (non-pairing) life of the helper; hidden while pairing is shown."""
        self.background = (state, self.clean(fields))
        if not self.showing_pairing():
            self.publish(state, self.background[1])
        elif self.sticky and self.sticky[0] == "pair_done":
            # Done only dismisses the instructions. Publish the live session
            # as soon as ANCS subscribes and withdraw it on disconnect.
            visible = dict(self.sticky[1])
            if state == "connected":
                visible["session"] = self.background[1]["session"]
            self.publish("pair_done", visible)

    def set_pairing_state(self, state, **fields):
        self.publish(state, self.clean(dict(fields, attempt=self.attempt)))

    def showing_pairing(self):
        return self.pair is not None or self.phase is not None or self.sticky is not None

    @staticmethod
    def clean(fields):
        return {name: str(value) for name, value in fields.items() if value is not None}

    def publish(self, state, fields, force=False):
        actions = recovery_actions(state, fields.get("reason"))
        if actions and self.phone:
            fields = {**self.phone_fields(), **fields}
        if self.current == (state, fields):
            if not force:
                return
        else:
            self.current = (state, fields)
            self.offers = {action: uuid.uuid4().hex for action in actions}
        event = {"event": "state", "state": state}
        event.update(fields)
        event.update({action + "_id": token for action, token in self.offers.items()})
        self.emit(event)

    def phone_fields(self):
        if not self.phone:
            return {}
        return {"phone": self.phone["name"], "address": self.phone["address"]}

    # ---- start-up and recovery ---------------------------------------------------------------

    def start(self):
        self.emit({"event": "hello", "version": PROTOCOL_VERSION})
        self.power_match = self.bus.add_signal_receiver(
            self.on_adapter_changed, signal_name="PropertiesChanged", dbus_interface=PROPERTIES,
            bus_name=BLUEZ, arg0=ADAPTER, path_keyword="path")
        self.begin()

    def begin(self):
        """(Re)check Bluetooth and, when a phone is remembered, start looking for it."""
        if self.phone and self.phone.get("removing"):
            return  # a stale retry must not reload an unrevoked record
        self.stop_bridge()
        try:
            objects = self.manager.GetManagedObjects()
        except self.dbus.DBusException as error:
            self.set_state("no_bluetooth", reason="no_bluez", detail=str(error))
            return
        try:
            self.adapter_path = pick_adapter(objects, self.adapter_name, require_power=False)
        except AdapterProblem as problem:
            self.adapter_path = None
            self.set_state("no_bluetooth", reason=problem.reason, detail=str(problem))
            return
        self.powered_off = not objects[self.adapter_path][ADAPTER].get("Powered", False)
        if self.powered_off:
            self.set_state("no_bluetooth", reason="powered_off")
            return
        incomplete = self.config.pairing_incomplete()
        if incomplete:
            self.phone = None
            self.set_state("pair_failed", reason=incomplete)
            return
        self.phone = self.config.load()
        if self.phone is None:
            self.set_state("unpaired")
            return
        self.start_bridge()

    def start_bridge(self):
        self.stop_bridge()
        if self.phone.get("removing"):
            self.set_state("forget_failed", reason="remove_failed", **self.phone_fields())
            return
        bridge = self.bridge_factory(self.bus, self.glib, self.dbus, self.phone["address"],
                                     self.socket_path, solicit=True)
        bridge.on_status = lambda *args: self.on_bridge_status(*args) if self.bridge is bridge else None
        bridge.loop = CallbackLoop(lambda: self.on_bridge_failed() if self.bridge is bridge else None)
        bridge.seen = self.seen
        self.bridge = bridge
        if not self.quiet_retry:
            self.last_bridge_problem = None
            self.set_state("connecting", **self.phone_fields())
        try:
            bridge.start()
        except RuntimeError as error:
            self.drop_bridge()
            if "advertising manager" in str(error):
                self.set_state("no_bluetooth", reason="no_le", detail=str(error))
            else:
                self.set_state("needs_repair", reason="not_paired", detail=str(error),
                               **self.phone_fields())
        except self.dbus.DBusException as error:
            self.drop_bridge()
            self.set_state("no_bluetooth", reason="no_bluez", detail=str(error))

    def drop_bridge(self):
        bridge, self.bridge = self.bridge, None
        if bridge is not None:
            bridge.on_status = None
            bridge.loop = None
            bridge.stop()

    def stop_bridge(self):
        self.drop_bridge()
        for name in ("repair_timer", "restart_timer"):
            source = getattr(self, name)
            if source:
                self.glib.source_remove(source)
                setattr(self, name, None)

    def on_bridge_status(self, state, detail=""):
        fields = self.phone_fields()
        if state == "not_ready":
            try:
                adapter = self.manager.GetManagedObjects().get(self.adapter_path, {}).get(ADAPTER, {})
            except self.dbus.DBusException:
                return
            self.on_adapter_changed(ADAPTER, adapter, [], path=self.adapter_path)
        elif state == "listening":
            self.cancel_repair_timer()
            self.last_bridge_problem = None
            self.quiet_retry = False
            self.set_state("connected", session=self.bridge.session, **fields)
        elif self.quiet_retry and state != "subscribe_failed":
            return   # still waiting for the phone to allow notifications: keep that message
        elif state in ("connecting", "waiting", "disconnected"):
            if state == "disconnected":
                self.cancel_repair_timer()
            self.set_state("connecting", detail=state, **fields)
        elif state in ("no_gatt", "no_ancs"):
            self.last_bridge_problem = state
            self.set_state("connecting", detail=state, **fields)
            if self.repair_timer is None:
                self.repair_timer = self.glib.timeout_add_seconds(REPAIR_AFTER_SECONDS,
                                                                  self.on_repair_timeout)
        elif state == "subscribe_failed":
            self.cancel_repair_timer()
            self.last_bridge_problem = state
            self.quiet_retry = True
            self.set_state("needs_repair", reason="not_allowed", detail=detail, **fields)

    def cancel_repair_timer(self):
        if self.repair_timer:
            self.glib.source_remove(self.repair_timer)
            self.repair_timer = None

    def on_repair_timeout(self):
        self.repair_timer = None
        if self.bridge is not None and self.last_bridge_problem in ("no_gatt", "no_ancs"):
            self.set_state("needs_repair", reason="no_ancs", detail=self.last_bridge_problem,
                           **self.phone_fields())
        return False

    def on_bridge_failed(self):
        """The bridge gave up (a timeout, a refused subscription...): start it again shortly."""
        permission = self.last_bridge_problem == "subscribe_failed"
        self.drop_bridge()
        if not permission:
            self.set_state("connecting", detail="restarting", **self.phone_fields())
        if self.restart_timer is None:
            delay = PERMISSION_RETRY_SECONDS if permission else BRIDGE_RESTART_SECONDS
            self.restart_timer = self.glib.timeout_add_seconds(delay, self.restart_bridge)

    def restart_bridge(self):
        self.restart_timer = None
        if self.phone is not None and self.pair is None and self.phase is None:
            self.start_bridge()
        return False

    def reset_retry(self):
        self.quiet_retry = False
        self.last_bridge_problem = None

    # ---- pairing -----------------------------------------------------------------------------

    def cmd_start_pairing(self, _message):
        if self.pair is not None or self.phase is not None or (self.phone and self.phone.get("removing")):
            return
        if self.adapter_path is None:
            self.begin()
            if self.adapter_path is None:
                return
        self.sticky = None
        self.attempt = uuid.uuid4().hex
        self.reset_retry()
        self.stop_bridge()
        # The bridge is stopped now, so the state to return to after a cancel is not "connected".
        self.background = (("connecting", self.clean(self.phone_fields())) if self.phone
                           else ("unpaired", {}))
        self.check_conflicts()

    def conflict_failed(self, reason):
        self.end_pairing()
        self.finish_with("pair_failed", reason=reason)
        if self.phone is not None:
            self.start_bridge()

    def check_conflicts(self):
        # A failed lookup must retire the old choices and leave the GLib
        # command watch alive for a fresh pairing attempt.
        try:
            objects = self.manager.GetManagedObjects()
        except self.dbus.DBusException:
            self.conflict_failed("conflicts")
            return
        stored = self.phone["address"] if self.phone else None
        self.conflicts = find_phone_devices(objects, stored)
        if not self.conflicts:
            self.open_pairing()
            return
        self.phase = "conflict"
        # Removing one phone can change the choices without ending the attempt.
        self.list_id = uuid.uuid4().hex
        fields = {"list_id": self.list_id, "count": len(self.conflicts)}
        for index, device in enumerate(self.conflicts[:MAXIMUM_CONFLICTS], start=1):
            fields[f"name{index}"] = device["name"]
            fields[f"address{index}"] = device["address"]
        self.set_pairing_state("pair_conflict", **fields)

    def current_list(self, message):
        return (self.phase == "conflict" and message.get("attempt") == self.attempt
                and message.get("list_id") == self.list_id)

    def cmd_pair_unlisted(self, message):
        if self.current_list(message):
            self.open_pairing()

    def cmd_remove_listed(self, message):
        if not self.current_list(message):
            return
        address = message.get("address", "")
        # Only a device that was offered on screen can be removed.
        match = next((device for device in self.conflicts[:MAXIMUM_CONFLICTS]
                      if device["address"].upper() == address.upper()), None)
        if match is None or not ADDRESS_PATTERN.fullmatch(address):
            return
        try:
            removed = self.remove_device(match["address"])
        except self.dbus.DBusException:
            removed = False
        if not removed:
            self.conflict_failed("remove_failed")
            return
        self.check_conflicts()

    def remove_device(self, address):
        """Removes a paired device from BlueZ; returns whether BlueZ accepted."""
        objects = self.manager.GetManagedObjects()
        for path, interfaces in objects.items():
            props = interfaces.get(DEVICE)
            if props is not None and str(props.get("Address", "")).upper() == address.upper():
                if not str(path).startswith(self.adapter_path + "/"):
                    return False
                try:
                    self.dbus.Interface(self.bus.get_object(BLUEZ, self.adapter_path),
                                        ADAPTER).RemoveDevice(path)
                    return True
                except self.dbus.DBusException as error:
                    print(f"[ANCS] Could not remove {address}: {error}", file=sys.stderr,
                          flush=True)
                    return False
        # A retry after removal in Bluetooth settings can find the bond already gone.
        return ADAPTER in objects.get(self.adapter_path, {})

    def open_pairing(self):
        self.phase = None
        self.list_id = None
        self.conflicts = []
        session = self.pair_factory(self.bus, self.glib, self.dbus, self.adapter_path,
                                    hooks=PairHooks(self))
        session.loop = CallbackLoop(lambda: self.on_pair_ended(session))
        self.pair = session
        try:
            session.start()
        except (RuntimeError, self.dbus.DBusException) as error:
            session.failure = ("error", str(error))
            self.on_pair_ended(session)

    def on_pair_opened(self, seconds):
        self.set_pairing_state("pair_open", seconds=seconds, name="Frame")

    def on_pair_confirm(self, phone, code, seconds):
        self.set_pairing_state("pair_confirm", phone=phone, prompt=self.pair.prompt_id,
                               code=code or "", seconds=seconds)

    def on_pair_prompt_expired(self):
        self.set_pairing_state("pair_open", seconds=self.pair.seconds_left() if self.pair else 0,
                               name="Frame", detail="expired")

    def on_pair_paired(self, address, alias):
        self.set_pairing_state("pair_verify", phone=alias, address=address)

    def on_pair_ended(self, session):
        if session is not self.pair:
            return
        result, address, failure = session.result, session.address, session.failure
        alias = session.alias or "iPhone"
        self.end_pairing()
        if result in ("ancs", "gatt"):
            try:
                self.config.save(address, alias)
            except OSError:
                try:
                    self.config.guard_pairing(b"storage")
                except OSError:
                    pass  # the original guard still blocks the previous phone
                self.finish_with("pair_failed", reason="storage")
                return
            self.phone = {"address": address.upper(), "name": alias}
            self.finish_with("pair_done", phone=alias, address=address,
                             ancs="yes" if result == "ancs" else "no")
        elif result == "none":
            # Only a classic-Bluetooth pairing came out of it, which cannot carry notifications.
            # Remove it so the next attempt starts clean.
            self.remove_device(address)
            self.finish_with("pair_failed", reason="classic_only", phone=alias)
        else:
            reason, detail = failure or ("error", "")
            if reason == "unverified":
                try:
                    self.config.guard_pairing(b"unverified")
                except OSError:
                    reason = "storage"
            self.finish_with("pair_failed", reason=reason, detail=detail)
        if self.phone is not None:
            self.start_bridge()

    def end_pairing(self):
        session, self.pair = self.pair, None
        self.attempt = None
        self.phase = None
        self.list_id = None
        self.conflicts = []
        if session is not None:
            session.loop = None
            session.stop()

    def finish_with(self, state, **fields):
        """A pairing result stays on screen until the user dismisses it."""
        fields = self.clean(fields)
        self.sticky = (state, fields)
        self.publish(state, fields)

    def cmd_confirm(self, message):
        if (self.pair is not None and self.pair.prompt_id and message.get("prompt") == self.pair.prompt_id
                and re.fullmatch(r"[0-9]{6}", self.pair.prompt_code or "") and message.get("code") == self.pair.prompt_code):
            self.phone = None
            # Agent1.Cancel may clear the accepted device before the page
            # cancels. The previous phone stays suspended either way.
            self.background = ("pair_failed", {"reason": "interrupted"})
            try:
                self.config.guard_pairing()
            except OSError:
                self.pair.answer(False)
                self.end_pairing()
                self.finish_with("pair_failed", reason="unsaved")
                return
            self.pair.answer(True)
            self.set_pairing_state("pair_wait")

    def cmd_reject(self, message):
        if (self.pair is not None and self.pair.prompt_id and message.get("prompt") == self.pair.prompt_id
                and self.pair.answer(False)):
            self.set_pairing_state("pair_open", seconds=self.pair.seconds_left(), name="Frame",
                                   detail="rejected")

    def cmd_cancel_attempt(self, message):
        if self.attempt is None or message.get("attempt") != self.attempt:
            return
        self.end_pairing()
        self.sticky = None
        self.resume()

    def resume(self):
        """Back to normal life after a pairing screen closes."""
        self.publish_background()
        if self.phone is not None and self.bridge is None:
            self.start_bridge()

    def publish_background(self):
        if self.background is not None:
            self.publish(self.background[0], self.background[1])

    def cmd_dismiss(self, _message):
        if self.sticky is None:
            return
        self.sticky = None
        self.publish_background()

    def cmd_forget(self, message):
        if (self.showing_pairing() or not self.phone or
                message.get("address", "").upper() != self.phone["address"].upper()):
            self.cmd_status({})
            return
        self.stop_bridge()
        self.reset_retry()
        # The worker shows "forgetting" for each attempt, even when the last
        # attempt failed for the same reason. Always send this attempt's result.
        self.current = None
        # Persist a retry target, never an instruction to reconnect on restart.
        self.phone["removing"] = True
        try:
            self.config.guard_removal()
            guarded = True
        except OSError:
            guarded = False
        try:
            self.config.save(self.phone["address"], self.phone["name"], removing=True)
        except OSError:
            self.set_state("forget_failed", reason="storage" if guarded else "unsaved", **self.phone_fields())
            return
        try:
            if not self.adapter_path or not self.remove_device(self.phone["address"]):
                self.set_state("forget_failed", reason="remove_failed", **self.phone_fields())
                return
            self.config.clear()
        except (OSError, self.dbus.DBusException):
            self.set_state("forget_failed", reason="remove_failed", **self.phone_fields())
            return
        self.phone = None
        self.set_state("unpaired")

    # ---- Bluetooth power ---------------------------------------------------------------------

    def on_adapter_changed(self, interface, changed, _invalidated, path=None):
        if (self.power_match is None or interface != ADAPTER or path != self.adapter_path
                or "Powered" not in changed or (self.phone and self.phone.get("removing"))):
            return
        if changed["Powered"]:
            if self.powered_off:
                if self.power_timer:
                    self.glib.source_remove(self.power_timer)
                    self.power_timer = None
                self.begin()
            return
        if self.powered_off or (self.current and self.current[1].get("reason") == "unsaved"):
            return
        self.powered_off = True
        self.stop_bridge()
        self.reset_retry()
        if self.pair and self.pair.accepted_device:
            try:
                self.config.guard_pairing(b"unverified")
            except OSError:
                pass  # the existing guard still blocks the prior phone
        self.end_pairing()
        self.sticky = None
        self.set_state("no_bluetooth", reason="powered_off")

    def cmd_power_on_adapter(self, _message):
        """Turns the adapter on, but only because the user pressed the button for it."""
        try:
            objects = self.manager.GetManagedObjects()
            path = self.adapter_path
            if (not self.powered_off or ADAPTER not in objects.get(path, {})
                    or objects[path][ADAPTER].get("Powered")):
                self.begin()
                return
            self.dbus.Interface(self.bus.get_object(BLUEZ, path), PROPERTIES).Set(
                ADAPTER, "Powered", self.dbus.Boolean(True))
        except self.dbus.DBusException as error:
            self.set_state("no_bluetooth", reason="powered_off", detail=str(error))
            return
        if self.powered_off and self.power_timer is None:
            self.power_timer = self.glib.timeout_add_seconds(POWER_ON_SETTLE_SECONDS,
                                                             self.after_power_on)

    def after_power_on(self):
        self.power_timer = None
        if self.powered_off:
            self.begin()
        return False

    def cmd_retry_connection(self, _message):
        if not self.showing_pairing() and not (self.phone and self.phone.get("removing")):
            self.reset_retry()
            self.begin()

    def cmd_status(self, _message):
        if self.current is not None:
            self.publish(self.current[0], self.current[1], force=True)

    def cmd_clear_notifications(self, message):
        """The Frame cleared these notifications (`ids`, separated by commas): clear them on the iPhone."""
        if self.bridge is None:
            return
        ids = [name for name in message.get("ids", "").split(",") if name.startswith(ID_PREFIX)]
        if ids:
            self.bridge.clear_on_phone(ids[:MAXIMUM_CLEARED])

    def cmd_quit(self, _message):
        if self.loop is not None:
            self.loop.quit()

    # ---- commands from the parent ------------------------------------------------------------

    def handle_line(self, line):
        try:
            text = line.decode("utf-8", errors="replace") if isinstance(line, bytes) else line
            if not text.strip():
                return
            message = json.loads(text)
        except ValueError:
            print("[ANCS] Ignoring a command that is not JSON", file=sys.stderr, flush=True)
            return
        if not isinstance(message, dict):
            print("[ANCS] Ignoring a command that is not an object", file=sys.stderr, flush=True)
            return
        message = {str(key): str(value) for key, value in message.items()}
        command = message.get("command", "")
        if command not in COMMANDS:
            print(f"[ANCS] Ignoring unknown command {command!r}", file=sys.stderr, flush=True)
            return
        if command in RECOVERY_COMMANDS:
            if (command not in self.offers or self.offers[command] != message.get("action_id")
                    or message.get("address") != self.current[1].get("address")):
                return
            # Consume before dispatch, even when the next state looks identical.
            self.offers.clear()
            self.current = None
        getattr(self, "cmd_" + command)(message)

    def on_stdin_closed(self):
        """The parent went away: nothing is left to serve, so stop and release Bluetooth."""
        if self.loop is not None:
            self.loop.quit()

    def stop(self):
        if self.power_match is not None:
            self.power_match.remove()
            self.power_match = None
        self.end_pairing()
        self.stop_bridge()
        if self.power_timer:
            self.glib.source_remove(self.power_timer)
            self.power_timer = None


class CommandReader:
    """Splits what arrives on stdin into lines and hands each to the service."""

    def __init__(self, service):
        self.service = service
        self.buffer = b""

    def feed(self, data):
        if not data:
            self.service.on_stdin_closed()
            return False
        self.buffer += data
        while b"\n" in self.buffer:
            line, self.buffer = self.buffer.split(b"\n", 1)
            self.service.handle_line(line)
        if len(self.buffer) > MAXIMUM_LINE_BYTES:
            self.buffer = b""   # never let a runaway sender grow it without bound
        return True

    def on_readable(self, descriptor, _condition):
        try:
            data = os.read(descriptor, 4096)
        except OSError:
            data = b""
        return self.feed(data)


def run_service(dbus, glib_module, adapter_name=None, output=None):
    """Runs the helper until it is told to quit or its parent goes away. Returns the exit code."""
    output = output or sys.stdout
    sys.stdout = sys.stderr   # the human-readable logging must not mix into the event stream

    def emit(event):
        output.write(json.dumps(event, ensure_ascii=False) + "\n")
        output.flush()

    try:
        runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
        if not runtime_dir:
            raise RuntimeError("XDG_RUNTIME_DIR is not set; start Frame Notify in a user session")
        config = PhoneConfig(state_directory())
        bus = dbus.SystemBus()
    except (RuntimeError, dbus.DBusException) as error:
        emit({"event": "fatal", "message": str(error)})
        return 1

    service = Service(bus, glib_module, dbus, os.path.join(runtime_dir, "frame-notify.sock"),
                      config, emit, adapter_name)
    service.loop = glib_module.MainLoop()
    reader = CommandReader(service)
    glib_module.io_add_watch(sys.stdin.fileno(), glib_module.PRIORITY_DEFAULT,
                             glib_module.IO_IN | glib_module.IO_HUP | glib_module.IO_ERR,
                             reader.on_readable)
    signal.signal(signal.SIGINT, lambda _signum, _frame: service.loop.quit())
    signal.signal(signal.SIGTERM, lambda _signum, _frame: service.loop.quit())
    try:
        service.start()
        service.loop.run()
    except KeyboardInterrupt:
        pass
    finally:
        service.stop()
    return 0
