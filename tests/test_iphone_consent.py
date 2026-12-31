"""Synthetic phone consent regressions. No daemon, sockets, processes or notification logs."""
import sandbox  # noqa: F401  (before the UI modules)
import io
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

UI = Path(__file__).resolve().parents[1] / "ui"
with mock.patch.object(sys, "path", [str(UI), *sys.path]):
    import frame_iphone as iphone
    import frame_phone as phone

with mock.patch.object(sys, "path", [str(iphone.HELPER.parent), *sys.path]):
    import ancs_bridge as blue
    import ancs_service as service

ADAPTER = "/org/bluez/hci99"
A, B = "02:00:00:00:00:01", "02:00:00:00:00:02"


def device(address):
    return ADAPTER + "/dev_" + address.replace(":", "_")


class Consent(unittest.TestCase):
    def setUp(self):
        # Keep the real helper's line protocol. Buffer commands so the phone or
        # prompt can change between the worker's checks and the helper's reply.
        self.launched = []
        self.now = 0
        self.slot = mock.Mock(returncode=0)
        self.slot.poll.return_value = None
        self.display = phone.Display(start=lambda text: self.launched.append(text) or self.slot,
                                     clock=lambda: self.now)
        self.worker = iphone.Worker(self.display, folder=Path(sandbox.HOME))
        self.worker.privacy = "full"  # explicit synthetic opt-in for queue and withdrawal checks
        self.worker.helper = mock.Mock(stdin=io.BytesIO())
        self.objects = {ADAPTER: {blue.ADAPTER: {"Powered": True}, blue.ADVERTISING_MANAGER: {}}}
        for address in (A, B):
            path = device(address)
            self.objects[path] = {blue.DEVICE: {"Address": address, "Alias": "Test phone", "Paired": False}}
            self.objects[path + "/service1"] = {blue.SERVICE: {"UUID": blue.SERVICE_UUID, "Device": path}}
        bus, dbus = mock.Mock(), mock.Mock(DBusException=RuntimeError)
        bus.get_object.side_effect = lambda _, path: path
        manager = mock.Mock()
        manager.GetManagedObjects.return_value = self.objects
        self.remove = manager.RemoveDevice
        dbus.Interface.side_effect = lambda path, iface: (
            mock.Mock(GetAll=lambda name: self.objects[path][name]) if path in (device(A), device(B)) else manager)
        self.config = mock.Mock(directory=sandbox.HOME)
        self.config.pairing_incomplete.return_value = False
        self.config.load.return_value = None
        self.helper = service.Service(bus, mock.Mock(), dbus, None, self.config, self.emit, bridge_factory=mock.Mock())
        self.helper.start()

    def emit(self, event):
        line = json.dumps(event).encode() + b"\n"
        with mock.patch.object(iphone.os, "read", return_value=line):
            self.worker.read_helper()

    def status(self):
        return self.worker.handle({"action": "status"})

    def rendered_request(self, action):
        status = self.status()
        fields = {"confirm": ("prompt", "code"), "reject": ("prompt",), "forget": ("address",),
                  "pair_unlisted": ("attempt", "list_id"), "remove_listed": ("attempt", "list_id"),
                  "cancel": ("attempt",)}.get(action, ())
        body = {"action": action, **{k: status[k] for k in fields if k in status}}
        if action in iphone.RECOVERY_ACTIONS:
            body["action_id"] = status[action + "_id"]
            if "address" in status:
                body["address"] = status["address"]
        if action == "remove_listed":
            body["address"] = status["address1"]
        return body

    def request(self, action):
        body = self.rendered_request(action)
        pipe = self.worker.helper.stdin
        start = pipe.tell()
        self.worker.handle(iphone.validate(body))
        return pipe.getvalue()[start:]

    def send(self, action):
        self.helper.handle_line(self.request(action))

    def open_pairing(self):
        # Suppress registration/advertising only. The real session receives the callbacks below.
        with mock.patch.object(blue.PairSession, "start"):
            self.send("start_pairing")
        self.session = self.helper.pair
        self.helper.on_pair_opened(300)

    def defer_advertising(self):
        # Exercise PairSession.start and stop, replacing only the exports, bus and timers.
        self.objects[device(A)][blue.DEVICE].update(Paired=True, Icon="phone")
        adapter = self.objects[ADAPTER][blue.ADAPTER]
        adapter.update(Pairable=False, PairableTimeout=60)
        manager, dbus = self.helper.manager, self.helper.dbus
        manager.Get.side_effect = lambda iface, name: adapter[name]
        manager.Set.side_effect = lambda iface, name, value: adapter.update({name: value})
        dbus.Boolean.side_effect = bool
        dbus.UInt32.side_effect = int
        exports = self.exports = {}

        class Export:
            def __init__(self, bus, path):
                if path in exports:
                    raise RuntimeError("path already exported")
                exports[path] = self

            def remove_from_connection(self):
                del exports[self.path]

        dbus.service.Object = Export
        dbus.service.method = lambda *args, **kwargs: lambda method: method
        self.timers = {}
        self.advertised = set()

        def schedule(seconds, callback):
            source = object()
            self.timers[source] = (seconds, callback)
            return source

        self.helper.glib.timeout_add_seconds.side_effect = schedule
        self.helper.glib.source_remove.side_effect = self.timers.pop
        manager.UnregisterAdvertisement.side_effect = lambda path, **kw: self.advertised.remove(path)

    def register_pairing(self):
        self.send("start_pairing")
        self.assertEqual(self.status()["state"], "pair_conflict")
        attempt = self.status()["attempt"]
        self.send("pair_unlisted")
        self.session = self.helper.pair
        path, complete = self.pending_advertisement()
        return attempt, path, complete

    def pending_advertisement(self):
        call = self.helper.manager.RegisterAdvertisement.call_args
        path = call.args[0]
        self.assertIn(path, self.exports)

        def complete(success=True):
            if success:
                self.advertised.add(path)
                call.kwargs["reply_handler"]()
            else:
                call.kwargs["error_handler"](RuntimeError("registration refused"))

        return path, complete

    def assert_advertising_stopped(self):
        self.assertFalse(self.advertised)
        self.assertFalse(self.timers)
        self.assertFalse(self.exports)
        adapter = self.objects[ADAPTER][blue.ADAPTER]
        self.assertEqual((adapter["Pairable"], adapter["PairableTimeout"]), (False, 60))

    def fire_once(self, seconds):
        source, = [key for key, (delay, _) in self.timers.items() if delay == seconds]
        _, callback = self.timers.pop(source)
        self.assertFalse(callback())

    def test_cancel_before_advertising_success_never_reopens_the_window(self):
        self.defer_advertising()
        attempt, path, complete = self.register_pairing()
        self.assertEqual(self.status()["attempt"], attempt)
        self.send("cancel")
        self.assertEqual(self.status()["state"], "unpaired")
        complete()
        reject = mock.Mock()
        self.session.ask(device(B), "", mock.Mock(), reject, code="234567")
        reject.assert_called_once()
        self.assertEqual(self.status()["state"], "unpaired")
        self.assertNotIn("attempt", self.status())
        self.helper.glib.timeout_add_seconds.assert_not_called()
        self.assert_advertising_stopped()
        self.assertEqual(self.helper.manager.UnregisterAdvertisement.call_count, 1)
        self.assertEqual(self.helper.manager.UnregisterAdvertisement.call_args.args[0], path)

    def test_early_advertising_success_opens_one_cancellable_window(self):
        self.defer_advertising()
        attempt, path, complete = self.register_pairing()
        complete()
        self.assertEqual((self.status()["state"], self.status()["attempt"]), ("pair_open", attempt))
        self.assertEqual(self.advertised, {path})
        self.assertEqual([seconds for seconds, _ in self.timers.values()], [blue.PAIR_WINDOW_SECONDS])
        self.send("cancel")
        self.assertEqual(self.status()["state"], "unpaired")
        self.assert_advertising_stopped()
        self.assertEqual(self.helper.manager.UnregisterAdvertisement.call_count, 1)

    def check_pairing_order(self, registration_first):
        self.defer_advertising()
        attempt, _, complete = self.register_pairing()
        if registration_first:
            complete()
        accept = self.prompt(B, "567123")
        prompt = self.status()
        self.assertEqual((prompt["attempt"], prompt["code"]), (attempt, "567123"))
        if not registration_first:
            complete()
        self.assertEqual(self.status(), prompt)
        self.assertCountEqual([delay for delay, _ in self.timers.values()],
                              [blue.PROMPT_SECONDS, blue.PAIR_WINDOW_SECONDS])
        self.send("confirm")
        accept.assert_called_once()
        self.assertEqual(self.status()["state"], "pair_wait")
        self.paired(B)
        self.assertEqual(self.status()["state"], "pair_verify")
        self.fire_once(blue.LINK_CHECK_SECONDS)
        self.assertEqual(self.status()["state"], "pair_done")
        self.config.save.assert_called_once_with(B, "Test phone")
        self.assert_advertising_stopped()

    def test_prompt_after_registration_can_complete_pairing(self):
        self.check_pairing_order(registration_first=True)

    def test_registration_during_prompt_preserves_the_same_actionable_code(self):
        self.check_pairing_order(registration_first=False)

    def test_prompt_expiry_after_registration_returns_to_a_cancellable_window(self):
        self.defer_advertising()
        attempt, _, complete = self.register_pairing()
        accept = self.prompt(B)
        complete()
        self.fire_once(blue.PROMPT_SECONDS)
        accept.assert_not_called()
        self.assertEqual((self.status()["state"], self.status()["attempt"]), ("pair_open", attempt))
        self.assertEqual(self.status()["detail"], "expired")
        self.send("cancel")
        self.assertEqual(self.status()["state"], "unpaired")
        self.assert_advertising_stopped()

    def test_registration_during_wait_keeps_the_original_deadline(self):
        self.defer_advertising()
        attempt, _, complete = self.register_pairing()
        self.prompt(B)
        self.send("confirm")
        deadline = dict(self.timers)
        self.assertEqual([delay for delay, _ in deadline.values()], [blue.PAIR_WINDOW_SECONDS])
        complete()
        self.assertEqual(self.timers, deadline)
        self.assertEqual((self.status()["state"], self.status()["attempt"]), ("pair_wait", attempt))
        self.fire_once(blue.PAIR_WINDOW_SECONDS)
        self.assertEqual((self.status()["state"], self.status()["reason"]), ("pair_failed", "timeout"))
        self.config.save.assert_not_called()
        self.assert_advertising_stopped()

    def test_refusal_while_waiting_only_allows_the_accepted_phone_to_finish(self):
        self.defer_advertising()
        attempt, _, complete = self.register_pairing()
        accepted = self.prompt(B)
        self.send("confirm")
        complete(False)
        self.assertEqual((self.status()["state"], self.status().get("attempt")), ("pair_wait", attempt))
        accepted.assert_called_once()
        reject = mock.Mock()
        self.session.ask(device(A), "", mock.Mock(), reject, code="123456")
        reject.assert_called_once()
        self.paired(A)
        self.assertEqual(self.status()["state"], "pair_wait")
        (_, expired), = self.timers.values()
        self.paired(B)
        self.assertFalse(expired())  # already dispatched before the bond arrived
        self.assertEqual(self.status()["state"], "pair_verify")
        self.fire_once(blue.LINK_CHECK_SECONDS)
        self.config.save.assert_called_once_with(B, "Test phone")
        self.assertEqual(self.status()["state"], "pair_done")
        self.helper.manager.UnregisterAdvertisement.assert_not_called()
        self.assert_advertising_stopped()

    def test_accepted_request_can_expire_before_any_registration_reply(self):
        self.defer_advertising()
        _, _, complete = self.register_pairing()
        self.prompt(B)
        self.send("confirm")
        self.fire_once(blue.PAIR_WINDOW_SECONDS)
        complete()
        self.paired(B)
        self.assertEqual(self.status()["reason"], "timeout")
        self.config.save.assert_not_called()
        self.helper.manager.UnregisterAdvertisement.assert_called_once()
        self.assert_advertising_stopped()

    def test_agent_cancel_after_refusal_cannot_reopen_an_unadvertised_window(self):
        self.defer_advertising()
        _, _, complete = self.register_pairing()
        self.prompt(B)
        self.send("confirm")
        complete(False)
        self.session.on_agent_cancelled()
        self.paired(B)
        self.assertEqual((self.status()["state"], self.status()["reason"]), ("pair_failed", "advertising"))
        self.config.save.assert_not_called()
        self.assert_advertising_stopped()

    def test_cancel_after_refusal_retires_the_accepted_phone_and_deadline(self):
        self.defer_advertising()
        _, _, complete = self.register_pairing()
        self.prompt(B)
        self.send("confirm")
        complete(False)
        self.assertEqual(self.status()["state"], "pair_wait")
        self.send("cancel")
        self.paired(B)
        self.assertEqual(self.status()["reason"], "interrupted")
        self.config.save.assert_not_called()
        self.assert_advertising_stopped()

    def check_interrupted_wait(self, outcome):
        self.defer_advertising()
        with tempfile.TemporaryDirectory() as root:
            folder = str(Path(root) / "frame-notify")
            self.helper.config = service.PhoneConfig(folder)
            self.helper.config.save(A, "Previous phone")
            self.helper.begin()
            _, _, complete = self.register_pairing()
            if outcome != "refusal":
                complete()
            self.prompt(B)
            self.send("confirm")
            if outcome == "agent":
                self.session.on_agent_cancelled()
                self.assertEqual(self.status()["state"], "pair_open")
                self.send("cancel")
                self.assertEqual(self.status()["reason"], "interrupted")
            elif outcome in ("timeout", "refusal"):
                if outcome == "refusal":
                    complete(False)
                self.assertEqual(self.status()["state"], "pair_wait")
                self.fire_once(blue.PAIR_WINDOW_SECONDS)
                self.assertEqual(self.status()["reason"], "timeout")
            self.helper.stop()
            self.assert_advertising_stopped()
            bridges = mock.Mock()
            restarted = service.Service(self.helper.bus, mock.Mock(), self.helper.dbus, None,
                                        service.PhoneConfig(folder), self.emit, bridge_factory=bridges)
            restarted.start()
            self.assertEqual((self.status()["state"], self.status()["reason"]), ("pair_failed", "interrupted"))
            self.assertEqual(restarted.config.load()["address"], A)
            bridges.assert_not_called()
            self.remove.assert_not_called()
            restarted.stop()

    def test_restart_after_window_expiry_reports_interrupted_setup(self):
        self.check_interrupted_wait("timeout")

    def test_refused_advertising_still_expires_if_no_bond_arrives(self):
        self.check_interrupted_wait("refusal")

    def test_restart_after_agent_then_page_cancel_reports_interrupted_setup(self):
        self.check_interrupted_wait("agent")

    def test_restart_while_waiting_for_a_bond_reports_interrupted_setup(self):
        self.check_interrupted_wait("restart")

    def test_registration_during_verification_keeps_only_the_link_check(self):
        self.defer_advertising()
        _, _, complete = self.register_pairing()
        self.prompt(B)
        self.send("confirm")
        self.paired(B)
        verifying = self.status()
        self.assertEqual((verifying["state"], verifying["address"]), ("pair_verify", B))
        complete()
        self.assertEqual(self.status(), verifying)
        self.assertEqual([delay for delay, _ in self.timers.values()], [blue.LINK_CHECK_SECONDS])
        self.fire_once(blue.LINK_CHECK_SECONDS)
        self.config.save.assert_called_once_with(B, "Test phone")
        self.assert_advertising_stopped()

    def test_advertising_refusal_after_bonding_leaves_verification_in_charge(self):
        self.defer_advertising()
        with tempfile.TemporaryDirectory() as root:
            config = service.PhoneConfig(str(Path(root) / "frame-notify"))
            self.helper.config = config
            _, _, complete = self.register_pairing()
            self.prompt(B)
            self.send("confirm")
            self.paired(B)
            complete(False)
            self.assertEqual(self.status()["state"], "pair_verify")
            self.fire_once(blue.LINK_CHECK_SECONDS)
            self.assertEqual(self.status()["state"], "pair_done")
            self.assertEqual(config.load()["address"], B)
            self.assertFalse(config.pairing_incomplete())
            self.assert_advertising_stopped()
            self.helper.manager.UnregisterAdvertisement.assert_not_called()

    def test_advertising_refusal_cannot_mask_an_unverified_bond(self):
        self.defer_advertising()
        _, _, complete = self.register_pairing()
        self.prompt(B)
        self.send("confirm")
        self.paired(B)
        del self.objects[device(B)]
        complete(False)
        self.fire_once(blue.LINK_CHECK_SECONDS)
        self.assertEqual(self.status()["reason"], "unverified")
        self.config.save.assert_not_called()
        self.assert_advertising_stopped()

    def test_cancelled_registration_failure_is_silent_but_current_failure_is_reported(self):
        self.defer_advertising()
        _, _, cancelled = self.register_pairing()
        self.send("cancel")
        cancelled(False)
        self.assertEqual(self.status()["state"], "unpaired")
        self.assert_advertising_stopped()
        _, _, current = self.register_pairing()
        current(False)
        self.assertEqual((self.status()["state"], self.status()["reason"]), ("pair_failed", "advertising"))
        self.helper.manager.UnregisterAdvertisement.assert_not_called()
        self.assert_advertising_stopped()

    def test_old_registration_success_releases_only_its_own_advertisement(self):
        self.defer_advertising()
        first, old_path, old = self.register_pairing()
        self.send("cancel")
        second, new_path, new = self.register_pairing()
        self.assertNotEqual(first, second)
        new()
        self.prompt(B, "234567")
        prompt, timers = self.status(), dict(self.timers)
        old()
        self.assertEqual(self.status(), prompt)
        self.assertEqual(self.timers, timers)
        self.assertEqual(self.advertised, {new_path})
        self.assertIn(new_path, self.exports)
        self.assertEqual(self.helper.manager.UnregisterAdvertisement.call_count, 1)
        self.assertEqual(self.helper.manager.UnregisterAdvertisement.call_args.args[0], old_path)
        self.send("reject")
        self.assertEqual(self.status()["attempt"], second)
        self.send("cancel")
        self.assert_advertising_stopped()
        self.assertEqual(self.helper.manager.UnregisterAdvertisement.call_count, 2)

    def test_retired_registration_error_and_hooks_cannot_replace_new_prompt(self):
        self.defer_advertising()
        _, _, old = self.register_pairing()
        hooks = self.session.hooks
        self.send("cancel")
        second, path, new = self.register_pairing()
        old(False)
        self.assertEqual(self.status()["attempt"], second)
        self.helper.manager.UnregisterAdvertisement.assert_not_called()
        new()
        accept = self.prompt(B, "234567")
        prompt = self.status()
        for callback, args in ((hooks.opened, (300,)), (hooks.confirm, ("Old", "123456", 40)),
                               (hooks.prompt_expired, ()), (hooks.paired, (A, "Old"))):
            with self.subTest(callback=callback.__name__):
                callback(*args)
                self.assertEqual(self.status(), prompt)
        self.assertEqual(self.advertised, {path})
        self.send("confirm")
        accept.assert_called_once()
        self.assertEqual(self.status()["state"], "pair_wait")
        self.send("cancel")
        self.assert_advertising_stopped()

    def test_late_pairing_and_bridge_replies_leave_the_resumed_bridge_alone(self):
        self.defer_advertising()
        self.objects[device(A)][blue.DEVICE].update(Adapter=ADAPTER, Connected=True)
        self.config.load.return_value = {"address": A, "name": "Test phone"}
        self.helper.bridge_factory = blue.Bridge
        self.helper.begin()
        _, first_bridge = self.pending_advertisement()
        _, _, pairing = self.register_pairing()
        self.send("cancel")
        active_path, resumed = self.pending_advertisement()
        resumed()
        state, timers = self.status(), dict(self.timers)
        self.assertEqual((state["state"], state["address"]), ("connecting", A))
        first_bridge()
        pairing()
        self.assertEqual(self.status(), state)
        self.assertEqual(self.timers, timers)
        self.assertEqual(self.advertised, {active_path})
        self.assertEqual(set(self.exports), {active_path})
        self.send("forget")
        self.assert_advertising_stopped()
        self.assertEqual(self.helper.manager.UnregisterAdvertisement.call_count, 3)

    def prompt(self, address=A, code="012345"):
        accept = mock.Mock()
        self.session.ask(device(address), "", accept, mock.Mock(), code=code)
        self.assertEqual(self.status()["state"], "pair_confirm")
        return accept

    def paired(self, address):
        path = device(address)
        self.objects[path][blue.DEVICE]["Paired"] = True
        self.session.on_properties_changed(blue.DEVICE, {"Paired": True}, [], path=path)

    def test_only_the_accepted_device_can_be_verified_and_saved(self):
        self.open_pairing()
        accepted = self.prompt()
        self.paired(B)
        self.assertEqual(self.status()["state"], "pair_confirm")
        accepted.assert_not_called()
        self.send("confirm")
        accepted.assert_called_once()
        self.paired(B)
        self.config.save.assert_not_called()
        self.paired(A)
        self.assertEqual(self.status()["address"], A)
        self.session.check_link()
        self.config.save.assert_called_once_with(A, "Test phone")
        self.assertEqual(self.status()["state"], "pair_done")

    def test_failed_bond_read_recovers_the_verified_address_for_restart_and_forget(self):
        with tempfile.TemporaryDirectory() as root:
            config = service.PhoneConfig(str(Path(root) / "frame-notify"))
            self.helper.config = config
            self.open_pairing()
            self.prompt()
            self.send("confirm")
            with mock.patch.object(self.helper.dbus, "Interface", side_effect=RuntimeError("read failed")):
                self.paired(A)
            self.assertNotIn("address", self.status())
            self.session.check_link()
            self.assertEqual((self.status()["state"], self.status()["address"]), ("pair_done", A))
            self.assertEqual(config.load(), {"address": A, "name": "Test phone", "removing": False})
            self.helper.stop()
            self.helper = service.Service(self.helper.bus, mock.Mock(), self.helper.dbus, None,
                                          config, self.emit, bridge_factory=mock.Mock())
            self.helper.start()
            self.assertEqual(self.status()["address"], A)
            self.send("forget")
            self.remove.assert_called_once_with(device(A))
            self.assertIsNone(config.load())

    def test_verification_requires_the_same_paired_device_even_with_ancs_present(self):
        for issue in ("gone", "unpaired", "missing", "invalid", "changed", "adapter", "ambiguous", "unreadable"):
            with self.subTest(issue=issue):
                self.objects[device(A)][blue.DEVICE]["Paired"] = False
                self.helper.bridge_factory.reset_mock()
                self.config.save.reset_mock()
                self.open_pairing()
                self.prompt()
                self.send("confirm")
                self.paired(A)
                snapshot = dict(self.objects)
                props = dict(snapshot[device(A)][blue.DEVICE])
                snapshot[device(A)] = {blue.DEVICE: props}
                if issue == "gone":
                    del snapshot[device(A)]
                elif issue == "unpaired":
                    props["Paired"] = False
                elif issue == "missing":
                    del props["Address"]
                elif issue == "invalid":
                    props["Address"] = device(A)
                elif issue == "changed":
                    props["Address"] = B
                elif issue == "adapter":
                    props["Adapter"] = "/org/bluez/hci98"
                elif issue == "ambiguous":
                    snapshot[device(B)] = {blue.DEVICE: props}
                failure = RuntimeError("no snapshot") if issue == "unreadable" else None
                with mock.patch.object(self.helper.manager, "GetManagedObjects", return_value=snapshot,
                                       side_effect=failure):
                    self.session.check_link()
                self.assertEqual((self.status()["state"], self.status()["reason"]), ("pair_failed", "unverified"))
                self.assertNotIn("address", self.status())
                self.config.save.assert_not_called()
                self.remove.assert_not_called()
                self.helper.bridge_factory.assert_not_called()

    def test_unverified_replacement_keeps_the_previous_phone_paused_on_restart(self):
        with tempfile.TemporaryDirectory() as root:
            config = service.PhoneConfig(str(Path(root) / "frame-notify"))
            self.helper.config = config
            config.save(B, "Previous phone")
            self.open_pairing()
            self.prompt()
            self.send("confirm")
            self.paired(A)
            del self.objects[device(A)]
            self.session.check_link()
            self.helper.stop()
            bridges = mock.Mock()
            self.helper = service.Service(self.helper.bus, mock.Mock(), self.helper.dbus, None,
                                          config, self.emit, bridge_factory=bridges)
            self.helper.start()
            self.assertEqual((self.status()["state"], self.status()["reason"]), ("pair_failed", "unverified"))
            bridges.assert_not_called()
            with self.assertRaises(ValueError):
                config.save(device(A), "Invalid")
            self.assertEqual(config.load()["address"], B)

    def test_cancelled_link_check_cannot_end_a_new_pairing(self):
        self.open_pairing()
        self.prompt(A)
        self.send("confirm")
        cancel = self.request("cancel")  # issued during pair_wait, delivered during pair_verify
        self.session.glib.timeout_add_seconds.return_value = 703
        self.paired(A)
        check = self.session.glib.timeout_add_seconds.call_args.args[1]
        old_loop = self.session.loop
        self.assertEqual(self.status()["state"], "pair_verify")
        self.helper.handle_line(cancel)
        self.assertEqual(self.status()["reason"], "interrupted")
        with self.subTest(stage="timer removed"):
            self.session.glib.source_remove.assert_any_call(703)
        self.open_pairing()
        accepted = self.prompt(B, "234567")
        prompt = self.status()["prompt"]
        self.assertFalse(check())  # an already dispatched callback must also be harmless
        old_loop.quit()
        self.assertEqual(self.status()["state"], "pair_confirm")
        self.assertEqual(self.status()["prompt"], prompt)
        self.send("confirm")
        accepted.assert_called_once()
        self.paired(B)
        self.session.check_link()
        self.assertEqual((self.status()["state"], self.status()["address"]), ("pair_done", B))

    def test_cancel_from_an_old_window_cannot_end_the_next_prompt(self):
        self.open_pairing()
        held = self.rendered_request("cancel")
        self.send("cancel")
        self.open_pairing()
        accept = self.prompt(B, "234567")
        current = self.status()
        with self.assertRaises(ValueError):
            self.worker.handle(iphone.validate(held))
        self.assertEqual(self.status(), current)
        self.display.poll()
        self.assertIn("234567", self.launched[-1], "the live prompt must still reach the display")
        self.send("confirm")
        accept.assert_called_once()
        self.paired(B)
        self.session.check_link()
        self.assertEqual((self.status()["state"], self.status()["address"]), ("pair_done", B))

    def test_cancel_replay_at_the_helper_cannot_close_a_new_attempt(self):
        self.open_pairing()
        line = self.request("cancel")
        self.helper.handle_line(line)
        self.assertEqual(self.status()["state"], "unpaired")
        self.open_pairing()
        accept = self.prompt(B)
        prompt = self.status()["prompt"]
        self.helper.handle_line(line)
        self.assertEqual(self.status()["state"], "pair_confirm")
        self.assertEqual(self.status()["prompt"], prompt)
        self.send("confirm")
        accept.assert_called_once()

    def test_attempt_spans_conflict_and_prompt_but_retires_on_cancel(self):
        self.objects[device(A)][blue.DEVICE].update(Paired=True, Icon="phone")
        self.send("start_pairing")
        self.assertEqual(self.status()["state"], "pair_conflict")
        attempt = self.status().get("attempt")
        self.assertRegex(attempt or "", r"^[0-9a-f]{32}$")
        with mock.patch.object(blue.PairSession, "start"):
            self.send("pair_unlisted")
        self.session = self.helper.pair
        self.helper.on_pair_opened(300)
        self.assertEqual(self.status()["attempt"], attempt)
        self.prompt(B)
        self.assertEqual(self.status()["attempt"], attempt)
        self.send("cancel")
        self.assertNotIn("attempt", self.status())
        self.send("start_pairing")
        self.assertNotEqual(self.status()["attempt"], attempt)
        self.send("cancel")
        self.assertEqual(self.status()["state"], "unpaired")

    def test_failed_conflict_reads_leave_the_command_reader_ready_for_pair(self):
        self.defer_advertising()
        reader = service.CommandReader(self.helper)
        with mock.patch.object(self.helper.manager, "GetManagedObjects", side_effect=RuntimeError("busy")) as read:
            for _ in range(2):
                self.assertTrue(reader.feed(self.request("start_pairing")))
                self.assertEqual((self.status()["state"], self.status()["reason"]), ("pair_failed", "conflicts"))
                self.assertNotIn("attempt", self.status())
            self.assertEqual(read.call_count, 2)
        self.helper.manager.RegisterAdvertisement.assert_not_called()
        self.assertTrue(reader.feed(self.request("start_pairing")))
        self.assertEqual(self.status()["state"], "pair_conflict")
        self.send("cancel")
        self.assert_advertising_stopped()

    def test_failed_pair_again_preserves_unverified_bond_until_new_confirmation(self):
        with tempfile.TemporaryDirectory() as root:
            config = service.PhoneConfig(str(Path(root) / "frame-notify"))
            self.helper.config = config
            self.open_pairing()
            self.prompt()
            self.send("confirm")
            self.paired(A)
            self.objects[device(A)][blue.DEVICE]["Icon"] = "phone"
            with mock.patch.object(self.helper.manager, "GetManagedObjects", side_effect=RuntimeError("busy")):
                self.session.check_link()
                self.assertEqual(self.status()["reason"], "unverified")
                self.send("start_pairing")
            self.assertEqual(self.status()["reason"], "conflicts")
            self.assertEqual(config.pairing_incomplete(), "unverified")
            self.send("start_pairing")
            self.assertEqual(self.status()["state"], "pair_conflict")
            self.helper.bridge_factory.assert_not_called()
            self.remove.assert_not_called()
            with mock.patch.object(blue.PairSession, "start"):
                self.send("pair_unlisted")
            self.session = self.helper.pair
            accept = self.prompt(B)
            self.assertIsNone(config.load())
            self.send("confirm")
            accept.assert_called_once()
            self.paired(B)
            self.session.check_link()
            self.assertEqual(config.load()["address"], B)
            self.assertFalse(config.pairing_incomplete())

    def test_conflict_removal_failures_retire_the_list_and_require_a_fresh_choice(self):
        self.defer_advertising()
        reader = service.CommandReader(self.helper)
        for stage in ("lookup", "refused", "refresh"):
            with self.subTest(stage=stage):
                self.send("start_pairing")
                attempt = self.status()["attempt"]
                remove = self.request("remove_listed")
                stale = self.request("cancel") + self.request("pair_unlisted") + remove
                failure = RuntimeError("busy")
                reads = {"lookup": [failure], "refused": [self.objects], "refresh": [self.objects, failure]}
                self.remove.reset_mock()
                self.remove.side_effect = failure if stage == "refused" else None
                with mock.patch.object(self.helper.manager, "GetManagedObjects", side_effect=reads[stage]):
                    self.assertTrue(reader.feed(remove + stale))
                self.assertEqual(self.status()["state"], "pair_failed")
                self.assertEqual(self.status()["reason"], "conflicts" if stage == "refresh" else "remove_failed")
                self.assertNotIn("attempt", self.status())
                self.assertNotIn("address1", self.status())
                self.assertEqual(self.remove.call_count, 0 if stage == "lookup" else 1)
                self.helper.manager.RegisterAdvertisement.assert_not_called()
                self.send("start_pairing")
                self.assertEqual(self.status()["state"], "pair_conflict")
                self.assertNotEqual(self.status()["attempt"], attempt)
                fresh = self.status()
                self.assertTrue(reader.feed(stale))
                self.assertEqual(self.status(), fresh)
                self.assertEqual(self.remove.call_count, 0 if stage == "lookup" else 1)
                self.helper.manager.RegisterAdvertisement.assert_not_called()
                self.send("cancel")
        self.assert_advertising_stopped()

    def test_conflict_choices_expire_when_the_list_changes_within_an_attempt(self):
        self.defer_advertising()
        self.objects[device(B)][blue.DEVICE].update(Paired=True, Icon="phone")
        self.send("start_pairing")
        old = self.status()
        stale = self.rendered_request("pair_unlisted"), self.rendered_request("remove_listed")
        buffered = self.request("pair_unlisted"), self.request("remove_listed")
        self.remove.side_effect = lambda path: self.objects.pop(path)
        # Remove B while A stays on both lists.
        self.helper.handle_line(json.dumps({**json.loads(buffered[1]), "address": B}))
        fresh = self.status()
        self.assertEqual(fresh["attempt"], old["attempt"])
        self.assertNotEqual(fresh["list_id"], old["list_id"])
        self.assertEqual(fresh["address1"], A)
        for body, line in zip(stale, buffered):
            with self.assertRaises(ValueError):
                self.worker.handle(body)
            self.helper.handle_line(line)
            self.assertEqual(self.status(), fresh)
        self.remove.assert_called_once_with(device(B))
        self.helper.manager.RegisterAdvertisement.assert_not_called()
        self.send("pair_unlisted")
        self.helper.manager.RegisterAdvertisement.assert_called_once()
        _, late = self.pending_advertisement()
        self.send("cancel")
        late()
        self.assert_advertising_stopped()

    def test_worker_and_helper_reject_wrong_or_unbound_conflict_choices(self):
        self.defer_advertising()
        self.send("start_pairing")
        current = self.status()
        for action in ("remove_listed", "pair_unlisted"):
            request = self.rendered_request(action)
            wire = json.loads(self.request(action))
            for field in ("attempt", "list_id"):
                for value in (None, "bad", "0" * 32):
                    with self.assertRaises(ValueError):
                        self.worker.handle({**request, field: value})
                    self.helper.handle_line(json.dumps({**wire, field: value}))
            if action == "remove_listed":
                with self.assertRaises(ValueError):
                    self.worker.handle({**request, "address": B})
                self.helper.handle_line(json.dumps({**wire, "address": B}))
        for action, command in (("removeold", "remove_conflict"), ("pairanyway", "pair_anyway")):
            with self.assertRaises(ValueError):
                iphone.validate({"action": action, "address": A})
            self.helper.handle_line(json.dumps({"command": command, "address": A}))
        self.assertEqual(self.status(), current)
        self.remove.assert_not_called()
        self.helper.manager.RegisterAdvertisement.assert_not_called()
        self.send("cancel")
        self.assert_advertising_stopped()

    def test_legacy_cancel_is_rejected_before_dispatch_and_ignored_by_the_helper(self):
        self.open_pairing()
        self.prompt()
        for action in ("cancel", "cancel_attempt"):
            for fields in ({}, {"attempt": None}, {"attempt": "invalid"}):
                with self.subTest(action=action, fields=fields), self.assertRaises(ValueError):
                    iphone.validate({"action": action, **fields})
            self.helper.handle_line(json.dumps({"command": action}))
        self.assertEqual(self.status()["state"], "pair_confirm")

    def test_legacy_workers_cannot_mistake_a_bound_request_for_bare_cancel(self):
        self.open_pairing()
        bound = iphone.validate(self.rendered_request("cancel"))
        self.assertEqual(bound, {"action": "cancel_attempt", "attempt": self.status()["attempt"]})
        self.assertEqual(json.loads(self.request("cancel")),
                         {"command": "cancel_attempt", "attempt": bound["attempt"]})

    def test_retired_cancel_cannot_discard_live_alerts(self):
        self.open_pairing()
        held = self.rendered_request("cancel")
        self.send("cancel")
        self.connect(B)
        self.notify("FIRST", session=B)
        self.display.poll()
        self.notify("NEXT", session=B)
        with self.subTest(stage="reject stale cancel"), self.assertRaises(ValueError):
            self.worker.handle(iphone.validate(held))
        self.release()
        self.assertEqual(self.launched, ["Fixture: FIRST — BODY", "Fixture: NEXT — BODY"])

    def test_no_answer_means_no_consent_even_for_the_prompting_phone(self):
        self.open_pairing()
        self.prompt()
        self.paired(A)
        self.assertEqual(self.status()["state"], "pair_confirm")

    def test_unrelated_pairing_cannot_finish_verification(self):
        self.open_pairing()
        self.prompt()
        self.paired(B)
        if self.status()["state"] == "pair_verify":
            self.session.check_link()
        self.config.save.assert_not_called()
        self.assertEqual(self.status()["state"], "pair_confirm")

    def test_unbound_requests_are_rejected_before_delivery(self):
        for body in ({"action": "confirm", "code": "012345"}, {"action": "forget"},
                     {"action": "forget", "address": "invalid"}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                iphone.validate(body)

    def test_buffered_confirmation_cannot_approve_a_replacement_prompt(self):
        self.open_pairing()
        for address, code in ((B, "123456"), (B, "012345"), (A, "012345")):
            with self.subTest(address=address, code=code):
                first = self.prompt()
                delayed = self.request("confirm")
                self.session.on_agent_cancelled()
                second = self.prompt(address, code)
                self.helper.handle_line(delayed)
                first.assert_not_called()
                second.assert_not_called()
                self.session.on_agent_cancelled()

    def test_helper_checks_code_at_delivery_and_accepts_the_matching_answer_once(self):
        self.open_pairing()
        accepted = self.prompt()
        line = self.request("confirm")
        self.helper.handle_line(json.dumps({**json.loads(line), "code": "654321"}))
        accepted.assert_not_called()
        self.helper.handle_line(line)
        self.helper.handle_line(line)
        accepted.assert_called_once()

    def test_cancel_after_acceptance_retires_the_device(self):
        self.open_pairing()
        self.prompt()
        self.send("confirm")
        self.session.on_agent_cancelled()
        self.paired(A)
        self.assertEqual(self.status()["state"], "pair_open")

    def test_delayed_rejection_leaves_the_next_prompt_usable(self):
        self.open_pairing()
        self.prompt()
        delayed = self.request("reject")
        self.session.on_agent_cancelled()
        accepted = self.prompt()
        self.helper.handle_line(delayed)
        self.send("confirm")
        accepted.assert_called_once()

    def test_live_session_delivers_before_done_and_keeps_queued_alerts_across_done(self):
        self.open_pairing()
        self.prompt()
        self.send("confirm")
        self.paired(A)
        self.session.check_link()
        self.helper.bridge.session = "live"
        self.helper.on_bridge_status("listening")
        self.assertEqual(self.status()["state"], "pair_done")
        self.notify("OLD", session="retired")
        self.display.poll()
        self.assertEqual(self.launched, [])
        self.notify("FIRST", session="live")
        self.display.poll()
        self.assertEqual(self.launched, ["Fixture: FIRST — BODY"])
        self.notify("NEXT", session="live")
        self.send("dismiss")
        self.assertEqual(self.status()["state"], "connected")
        self.release()
        self.assertEqual(self.launched, ["Fixture: FIRST — BODY", "Fixture: NEXT — BODY"])

    def replace_phone(self, directory, *, writable):
        config = service.PhoneConfig(directory)
        config.save(A, "Previous phone")
        self.objects[device(A)][blue.DEVICE]["Paired"] = True
        self.helper.config = config
        self.helper.begin()
        self.assertEqual(self.status()["address"], A)
        self.send("start_pairing")
        self.assertEqual(self.status()["state"], "pair_conflict")
        with mock.patch.object(blue.PairSession, "start"):
            self.send("pair_unlisted")
        self.session = self.helper.pair
        self.helper.on_pair_opened(300)
        accepted = self.prompt(B)
        self.send("confirm")
        accepted.assert_called_once()
        self.paired(B)
        if writable:
            self.session.check_link()
        else:
            with mock.patch.object(config, "save", side_effect=PermissionError("read-only")):
                self.session.check_link()
        result = self.status()
        if not writable:
            with self.subTest(stage="before restart"):
                self.assertIsNone(self.helper.bridge, "neither phone may forward after an unsaved replacement")
        self.helper.stop()
        bridges = mock.Mock()
        self.helper = service.Service(self.helper.bus, mock.Mock(), self.helper.dbus, None,
                                      service.PhoneConfig(directory), self.emit, bridge_factory=bridges)
        self.helper.start()
        return result, bridges

    def test_failed_replacement_save_does_not_claim_success_or_resume_the_previous_phone(self):
        with tempfile.TemporaryDirectory() as root:
            result, bridges = self.replace_phone(str(Path(root) / "frame-notify"), writable=False)
            with self.subTest(stage="pairing"):
                self.assertEqual((result["state"], result["reason"]), ("pair_failed", "storage"))
            with self.subTest(stage="restart"):
                self.assertEqual((self.status()["state"], self.status()["reason"]), ("pair_failed", "storage"))
                bridges.assert_not_called()
                self.remove.assert_not_called()

    def test_saved_replacement_reconnects_only_to_the_confirmed_phone(self):
        with tempfile.TemporaryDirectory() as root:
            result, bridges = self.replace_phone(str(Path(root) / "frame-notify"), writable=True)
            self.assertEqual((result["state"], result["address"]), ("pair_done", B))
            self.assertEqual(self.status()["address"], B)
            self.assertEqual(bridges.call_count, 1)
            self.assertEqual(bridges.call_args.args[3], B)

    def test_cancelled_replacement_stays_suspended_without_reporting_a_storage_failure(self):
        with tempfile.TemporaryDirectory() as root:
            folder = str(Path(root) / "frame-notify")
            self.helper.config = service.PhoneConfig(folder)
            self.helper.config.save(A, "Previous phone")
            self.objects[device(A)][blue.DEVICE]["Paired"] = True
            self.helper.begin()
            self.send("start_pairing")
            with mock.patch.object(blue.PairSession, "start"):
                self.send("pair_unlisted")
            self.session = self.helper.pair
            self.prompt(B)
            self.send("confirm")
            self.assertEqual(self.status()["state"], "pair_wait")
            self.send("cancel")
            self.helper.stop()
            bridges = mock.Mock()
            self.helper = service.Service(self.helper.bus, mock.Mock(), self.helper.dbus, None,
                                          service.PhoneConfig(folder), self.emit, bridge_factory=bridges)
            self.helper.start()
            bridges.assert_not_called()
            self.assertEqual(self.status()["reason"], "interrupted")
            self.open_pairing()
            self.prompt(B)
            self.send("confirm")
            self.paired(B)
            self.session.check_link()
            self.assertEqual(service.PhoneConfig(folder).load()["address"], B)
            self.assertFalse(self.helper.config.pairing_incomplete())

    def connect(self, address=A):
        self.config.load.return_value = {"address": address, "name": "Test phone"}
        self.objects[device(address)][blue.DEVICE]["Paired"] = True
        self.helper.begin()
        self.helper.bridge.session = address
        self.helper.on_bridge_status("listening")
        self.assertEqual(self.status()["address"], address)

    def test_delayed_pair_cannot_interrupt_a_newly_connected_phone(self):
        request = self.rendered_request("start_pairing")
        held = self.request("start_pairing")
        self.connect()
        connected = self.status()
        self.notify("FIRST")
        self.display.poll()
        self.notify("NEXT")
        with self.assertRaises(ValueError):
            self.worker.handle(request)
        self.helper.handle_line(held)
        self.assertEqual(self.status(), connected)
        self.release()
        self.assertEqual(self.launched, ["Fixture: FIRST — BODY", "Fixture: NEXT — BODY"])
        self.remove.assert_not_called()

    def test_returning_to_unpaired_retires_pair_but_polling_does_not(self):
        original = self.rendered_request("start_pairing")
        held = self.request("start_pairing")
        self.helper.handle_line('{"command":"status"}')
        self.assertEqual(self.rendered_request("start_pairing"), original)
        self.open_pairing()
        self.send("cancel")
        self.assertEqual(self.status()["state"], "unpaired")
        with self.assertRaises(ValueError):
            self.worker.handle(original)
        with mock.patch.object(blue.PairSession, "start") as start:
            self.helper.handle_line(held)
            start.assert_not_called()
            self.send("start_pairing")
            start.assert_called_once()

    def test_repeated_repair_needs_a_fresh_action_for_the_displayed_phone(self):
        self.connect()
        self.helper.on_bridge_status("subscribe_failed")
        old = self.rendered_request("retry_connection")
        held = self.request("retry_connection")
        self.send("retry_connection")
        self.helper.on_bridge_status("subscribe_failed")
        state = self.status()
        self.assertNotEqual(old["action_id"], state["retry_connection_id"])
        self.helper.bridge_factory.reset_mock()
        with self.assertRaises(ValueError):
            self.worker.handle(old)
        self.helper.handle_line(held)
        for action in ("start_pairing", "retry_connection"):
            request = self.rendered_request(action)
            wire = json.loads(self.request(action))
            for invalid in ({"address": B}, {"address": None}, {"action_id": None},
                            {"action_id": "bad"}, {"action_id": old["action_id"]}):
                with self.assertRaises(ValueError):
                    self.worker.handle({**request, **invalid})
                self.helper.handle_line(json.dumps({**wire, **invalid}))
            self.helper.handle_line(json.dumps({"command": action}))
        self.helper.bridge_factory.assert_not_called()
        self.assertEqual(self.status(), state)
        self.send("retry_connection")
        self.helper.bridge_factory.assert_called_once()

    def test_legacy_recovery_commands_cannot_act_on_current_state(self):
        for action in ("pair", "retry", "poweron"):
            with self.assertRaises(ValueError):
                iphone.validate({"action": action})
        for command in ("pair", "retry", "power_on"):
            self.helper.handle_line(json.dumps({"command": command}))
        self.assertEqual(self.status()["state"], "unpaired")
        self.helper.manager.Set.assert_not_called()
        self.helper.manager.RegisterAdvertisement.assert_not_called()

    def test_delayed_retry_preserves_a_partial_alert_after_recovery(self):
        calls = self.pending_subscriptions()
        calls[0]["reply_handler"]()
        calls[1]["error_handler"](RuntimeError("permission"))
        self.assertEqual(self.status()["state"], "needs_repair")
        held = self.request("retry_connection")
        self.send("retry_connection")
        calls[2]["reply_handler"]()
        calls[3]["reply_handler"]()
        connected = self.status()
        bridge = self.helper.bridge
        bridge.forward = mock.Mock()
        bridge.on_event(struct.pack("<BBBBI", 0, 0, 0, 1, 2))
        response = self.attribute_reply(2)
        bridge.on_data(response[:8])
        self.helper.handle_line(held)
        bridge.on_data(response[8:])
        self.assertEqual(self.status(), connected)
        self.assertEqual(len(calls), 4)
        self.assertEqual([c.args[0] for c in bridge.forward.call_args_list], [2])

    def test_power_loss_on_the_selected_adapter_retires_the_session_until_restored(self):
        calls = self.pending_subscriptions()
        calls[0]["reply_handler"]()
        calls[1]["reply_handler"]()
        previous = self.status()

        def power(path, enabled):
            if path == ADAPTER:
                self.objects[path][blue.ADAPTER]["Powered"] = enabled
            for receiver in self.helper.bus.add_signal_receiver.call_args_list:
                if receiver.kwargs["signal_name"] == "PropertiesChanged":
                    receiver.args[0](blue.ADAPTER, {"Powered": enabled}, [], path=path)

        power("/org/bluez/hci98", False)
        self.assertEqual(self.status(), previous)
        power(ADAPTER, False)
        self.assertEqual(self.status()["state"], "no_bluetooth")
        self.assertEqual(self.status()["reason"], "powered_off")
        self.assertNotIn("session", self.status())
        held = self.request("power_on_adapter")
        self.helper.manager.Set.assert_not_called()
        power(ADAPTER, True)
        calls[2]["reply_handler"]()
        calls[3]["reply_handler"]()
        self.assertEqual(self.status()["state"], "connected")
        self.assertNotEqual(self.status()["session"], previous["session"])
        self.helper.handle_line(held)
        self.helper.manager.Set.assert_not_called()

    def test_not_ready_checks_power_and_only_an_explicit_action_powers_the_selected_adapter(self):
        self.defer_advertising()
        self.objects["/org/bluez/hci0"] = {blue.ADAPTER: {"Powered": False}}
        self.objects[device(A)][blue.DEVICE].update(Adapter=ADAPTER, Connected=False)
        self.config.load.return_value = {"address": A, "name": "Test phone"}
        remote = mock.Mock()
        original = self.helper.dbus.Interface.side_effect
        self.helper.dbus.Interface.side_effect = lambda path, iface: (
            remote if iface == blue.DEVICE else original(path, iface))
        self.helper.bridge_factory = blue.Bridge
        self.helper.begin()
        _, complete = self.pending_advertisement()
        complete()
        self.objects[ADAPTER][blue.ADAPTER]["Powered"] = False
        error = mock.Mock()
        error.get_dbus_name.return_value = "org.bluez.Error.NotReady"
        remote.Connect.call_args.kwargs["error_handler"](error)
        self.assertEqual(self.status()["reason"], "powered_off")
        self.assert_advertising_stopped()
        self.helper.manager.Set.assert_not_called()
        self.send("power_on_adapter")
        self.helper.manager.Set.assert_called_once_with(blue.ADAPTER, "Powered", True)
        self.helper.bus.get_object.assert_called_with(blue.BLUEZ, ADAPTER)
        self.fire_once(service.POWER_ON_SETTLE_SECONDS)
        self.assertEqual(self.status()["state"], "connecting")
        self.send("forget")
        self.assert_advertising_stopped()

    def prepare_gatt(self):
        service_path = device(A) + "/service1"
        for name, uuid in (("data", blue.DATA_SOURCE_UUID), ("source", blue.NOTIFICATION_SOURCE_UUID),
                           ("control", blue.CONTROL_POINT_UUID)):
            self.objects[service_path + "/" + name] = {blue.CHARACTERISTIC: {"UUID": uuid, "Service": service_path}}
        callbacks = []
        self.helper.manager.StartNotify.side_effect = lambda **kw: callbacks.append(kw)
        self.config.load.return_value = {"address": A, "name": "Test phone"}
        return callbacks

    def pending_subscriptions(self):
        # Use the actual two-stage subscription, with GATT ready and advertising omitted.
        self.objects[device(A)][blue.DEVICE].update(Paired=True, Connected=True, ServicesResolved=True)
        callbacks = self.prepare_gatt()
        self.helper.bridge_factory = lambda *args, **kw: blue.Bridge(*args, solicit=False)
        self.helper.begin()
        self.assertEqual(len(callbacks), 1)
        return callbacks

    def check_bridge_order(self, registration_first, refused=False):
        self.defer_advertising()
        calls = self.prepare_gatt()
        interfaces = self.objects[device(A)]
        interfaces[blue.DEVICE].update(Adapter=ADAPTER, Connected=False, ServicesResolved=False)
        remote = mock.Mock()
        original = self.helper.dbus.Interface.side_effect
        self.helper.dbus.Interface.side_effect = lambda path, iface: (
            remote if iface == blue.DEVICE else original(path, iface))
        self.helper.bridge_factory = blue.Bridge
        self.helper.begin()
        bridge = self.helper.bridge
        bridge.forward = mock.Mock()
        _, complete = self.pending_advertisement()

        def signal(connected):
            changed = {"Connected": connected, "ServicesResolved": connected}
            # Replace the properties so the startup snapshot still says disconnected.
            interfaces[blue.DEVICE] = {**interfaces[blue.DEVICE], **changed}
            bridge.on_properties_changed(blue.DEVICE, changed, [], path=device(A))

        remote.Connect.assert_not_called()
        if registration_first:
            complete()
            remote.Connect.assert_called_once()
        signal(True)
        calls[0]["reply_handler"]()
        calls[1]["reply_handler"]()
        self.assertEqual(self.status()["state"], "connected")
        session = self.status()["session"]
        for uid in (3, 2, 6):
            bridge.on_event(struct.pack("<BBBBI", 0, 0, 0, 1, uid))
            self.helper.manager.WriteValue.call_args.kwargs["reply_handler"]()
            response = self.attribute_reply(uid)
            bridge.on_data(response[:8])
            if uid == 2:
                if registration_first:
                    remote.Connect.call_args.kwargs["reply_handler"]()
                else:
                    complete(success=not refused)
                self.assertEqual(self.status()["state"], "connected")
                self.assertEqual(self.status()["session"], session)
            bridge.on_data(response[8:])
        self.assertEqual([c.args[0] for c in bridge.forward.call_args_list], [3, 2, 6])
        self.assertEqual(self.helper.manager.WriteValue.call_count, 3)
        (delay, refresh), = self.timers.values()
        self.assertEqual(delay, 10)
        self.assertTrue(refresh())
        self.assertEqual(self.status()["session"], session)
        self.assertEqual(remote.Connect.call_count, 1 if registration_first else 0)
        self.assertEqual(len(calls), 2)

        signal(False)
        self.assertEqual(self.status()["state"], "connecting")
        self.assertEqual(remote.Connect.call_count, 2 if registration_first else 1)
        if refused:
            self.assertEqual(self.helper.manager.RegisterAdvertisement.call_count, 2)
            _, retry = self.pending_advertisement()
            retry()
        signal(True)
        calls[2]["reply_handler"]()
        calls[3]["reply_handler"]()
        self.assertEqual(len(calls), 4)
        self.assertEqual(self.status()["state"], "connected")
        self.assertNotEqual(self.status()["session"], session)
        self.assertEqual(len(self.timers), 1)
        self.send("forget")
        self.assert_advertising_stopped()
        self.assertEqual(self.helper.manager.UnregisterAdvertisement.call_count, 1)

    def test_registration_before_connection_starts_one_connect_and_subscription(self):
        self.check_bridge_order(registration_first=True)

    def test_registration_while_listening_preserves_session_and_partial_reply(self):
        self.check_bridge_order(registration_first=False)

    def test_refusal_while_listening_preserves_partial_reply_and_retries_on_disconnect(self):
        self.check_bridge_order(registration_first=False, refused=True)

    def test_unavailable_device_read_uses_only_a_current_matching_bond(self):
        self.defer_advertising()
        calls = self.prepare_gatt()
        props = self.objects[device(A)][blue.DEVICE]
        props.update(Adapter=ADAPTER, Connected=True, ServicesResolved=True)
        self.helper.bridge_factory = blue.Bridge
        self.helper.begin()
        _, complete = self.pending_advertisement()
        original = self.helper.dbus.Interface.side_effect
        unavailable = mock.Mock()
        unavailable.GetAll.side_effect = RuntimeError("unavailable")
        self.helper.dbus.Interface.side_effect = lambda path, iface: (
            unavailable if path == device(A) and iface == blue.PROPERTIES else original(path, iface))
        props["Address"] = B
        complete()
        self.assertEqual(calls, [])
        props["Address"] = A
        self.helper.bridge.periodic_refresh()
        calls[0]["reply_handler"]()
        calls[1]["reply_handler"]()
        self.assertEqual((self.status()["state"], self.status()["address"]), ("connected", A))
        self.send("forget")
        self.assert_advertising_stopped()

    def test_refusal_before_listening_restarts_unless_forgotten(self):
        self.defer_advertising()
        self.prepare_gatt()
        self.objects[device(A)][blue.DEVICE].update(Adapter=ADAPTER, Connected=True, ServicesResolved=False)
        self.helper.bridge_factory = blue.Bridge
        self.helper.begin()
        _, first = self.pending_advertisement()
        first(False)
        self.assertEqual((self.status()["state"], self.status()["detail"]), ("connecting", "restarting"))
        self.fire_once(service.BRIDGE_RESTART_SECONDS)
        _, retry = self.pending_advertisement()
        self.send("forget")
        retry(False)
        self.assertEqual(self.status()["state"], "unpaired")
        self.helper.manager.StartNotify.assert_not_called()
        self.helper.manager.UnregisterAdvertisement.assert_not_called()
        self.assert_advertising_stopped()

    def test_late_source_success_cannot_claim_connected_or_skip_resubscription(self):
        calls = self.pending_subscriptions()
        calls[0]["reply_handler"]()  # data ready, source still pending
        bridge = self.helper.bridge
        bridge.refresh({"Connected": False})
        calls[1]["reply_handler"]()
        self.assertNotEqual(self.status()["state"], "connected")
        bridge.refresh({"Connected": True, "ServicesResolved": True})
        self.assertEqual(len(calls), 3)
        calls[2]["reply_handler"]()
        calls[3]["reply_handler"]()
        self.assertEqual(self.status()["state"], "connected")
        self.notify("FRESH", session=bridge.session)
        self.display.poll()
        self.assertEqual(self.launched, ["Fixture: FRESH — BODY"])

    def attribute_writes(self):
        calls = self.pending_subscriptions()
        calls[0]["reply_handler"]()
        calls[1]["reply_handler"]()
        bridge = self.helper.bridge
        bridge.forward = mock.Mock()
        writes = []
        self.helper.manager.WriteValue.side_effect = lambda *args, **kw: writes.append(kw["error_handler"])
        return bridge, calls, writes

    @staticmethod
    def attribute_reply(uid, app=b""):
        fields = ((0, app), (1, b"TITLE"), (2, b""), (3, b"BODY"), (5, b"20261231T100000"))
        return struct.pack("<BI", 0, uid) + b"".join(struct.pack("<BH", i, len(v)) + v for i, v in fields)

    def test_retired_write_error_cannot_drop_alert_after_reconnect(self):
        bridge, calls, writes = self.attribute_writes()
        bridge.on_event(struct.pack("<BBBBI", 0, 0, 0, 1, 1))
        bridge.refresh({"Connected": False})
        bridge.refresh({"Connected": True, "ServicesResolved": True})
        calls[2]["reply_handler"]()
        calls[3]["reply_handler"]()
        bridge.on_event(struct.pack("<BBBBI", 0, 0, 0, 1, 2))
        writes[0](RuntimeError("disconnected"))
        bridge.on_data(self.attribute_reply(2))
        self.assertEqual([c.args[0] for c in bridge.forward.call_args_list], [2])

    def test_disconnect_edge_retires_a_request_even_when_getall_is_connected_again(self):
        bridge, calls, writes = self.attribute_writes()
        original = bridge.session
        event = struct.pack("<BBBBI", 0, 0, 0, 1, 5)
        bridge.on_event(event)
        # The same GATT paths are already live again when the first signal is handled.
        bridge.on_properties_changed(blue.DEVICE, {"Connected": False, "ServicesResolved": False},
                                     [], path=device(A))
        bridge.on_properties_changed(blue.DEVICE, {"Connected": True, "ServicesResolved": True},
                                     [], path=device(A))
        if len(calls) > 2:
            calls[2]["reply_handler"]()
            calls[3]["reply_handler"]()
        bridge.on_event(event)  # UIDs can be reused on the new connection
        writes[0](RuntimeError("old write failed"))
        bridge.on_data(self.attribute_reply(5))
        self.assertEqual([c.args[0] for c in bridge.forward.call_args_list], [5])
        self.assertNotEqual(self.status()["session"], original)
        self.assertEqual(len(calls), 4)

    def test_fast_reconnect_starts_a_fresh_read_without_waiting_for_old_data(self):
        bridge, calls, writes = self.attribute_writes()
        bridge.on_event(struct.pack("<BBBBI", 0, 0, 0, 1, 1))
        self.assertEqual(len(writes), 1)
        bridge.on_properties_changed(blue.DEVICE, {"Connected": False}, [], path=device(A))
        self.assertEqual(len(calls), 3, "resubscribe using the already reconnected GetAll snapshot")
        calls[2]["reply_handler"]()
        calls[3]["reply_handler"]()
        bridge.on_event(struct.pack("<BBBBI", 0, 0, 0, 1, 5))
        self.assertEqual(len(writes), 2)
        bridge.on_data(self.attribute_reply(5))
        self.assertEqual([c.args[0] for c in bridge.forward.call_args_list], [5])

    def test_unrelated_disconnect_and_connected_refresh_keep_the_current_request(self):
        bridge, calls, _ = self.attribute_writes()
        original = bridge.session
        bridge.on_event(struct.pack("<BBBBI", 0, 0, 0, 1, 5))
        bridge.on_properties_changed(blue.DEVICE, {"Connected": False}, [], path=device(B))
        bridge.on_properties_changed(blue.DEVICE, {"Connected": True}, [], path=device(A))
        bridge.on_data(self.attribute_reply(5))
        self.assertEqual([c.args[0] for c in bridge.forward.call_args_list], [5])
        self.assertEqual(self.status()["session"], original)
        self.assertEqual(len(calls), 2)

    def test_each_write_owns_only_its_response_even_within_one_connection(self):
        bridge, _, writes = self.attribute_writes()
        bridge.on_event(struct.pack("<BBBBI", 0, 0, 0, 1, 1))
        bridge.on_data(self.attribute_reply(1, b"fixture"))
        writes[0](RuntimeError("late attribute error during app lookup"))
        bridge.forward.assert_not_called()
        bridge.on_data(b"\x01fixture\x00\x00\x04\x00Test")
        bridge.on_event(struct.pack("<BBBBI", 0, 0, 0, 1, 2))
        writes[1](RuntimeError("late app lookup error"))
        bridge.on_data(self.attribute_reply(2))
        self.assertEqual([c.args[0] for c in bridge.forward.call_args_list], [1, 2])

    def test_current_write_failure_advances_to_the_next_alert(self):
        bridge, _, writes = self.attribute_writes()
        for uid in (1, 2):
            bridge.on_event(struct.pack("<BBBBI", 0, 0, 0, 1, uid))
        writes[0](RuntimeError("current request failed"))
        bridge.on_data(self.attribute_reply(2))
        self.assertEqual([c.args[0] for c in bridge.forward.call_args_list], [2])

    def test_old_data_success_cannot_subscribe_the_new_session_twice(self):
        calls = self.pending_subscriptions()
        bridge = self.helper.bridge
        bridge.refresh({"Connected": False})
        bridge.refresh({"Connected": True, "ServicesResolved": True})
        self.assertEqual(len(calls), 2)
        calls[0]["reply_handler"]()
        self.assertEqual(len(calls), 2)
        calls[1]["reply_handler"]()
        calls[2]["reply_handler"]()
        self.assertEqual(self.status()["state"], "connected")

    def test_late_connect_success_cannot_silence_a_listening_session(self):
        calls = self.pending_subscriptions()
        bridge = self.helper.bridge
        connect = mock.Mock()
        original = bridge.dbus.Interface.side_effect
        bridge.dbus.Interface.side_effect = lambda path, iface: connect if iface == blue.DEVICE else original(path, iface)
        bridge.refresh({"Connected": False})
        late = connect.Connect.call_args.kwargs["reply_handler"]
        bridge.refresh({"Connected": True, "ServicesResolved": True})
        calls[1]["reply_handler"]()
        calls[2]["reply_handler"]()
        self.notify("FIRST", session=bridge.session)
        self.release()
        late()
        bridge.periodic_refresh()
        self.notify("NEXT", session=bridge.session)
        self.release()
        self.assertEqual(self.launched, ["Fixture: FIRST — BODY", "Fixture: NEXT — BODY"])
        self.assertEqual(self.status()["state"], "connected")
        self.assertEqual(self.status()["session"], bridge.session)

    def test_late_subscription_error_after_forget_cannot_restart_the_retired_bridge(self):
        calls = self.pending_subscriptions()
        calls[0]["reply_handler"]()
        self.send("forget")
        self.assertEqual(self.status()["state"], "unpaired")
        calls[1]["error_handler"](RuntimeError("late"))
        self.assertEqual(self.status()["state"], "unpaired")
        self.assertIsNone(self.helper.bridge)

    def test_late_subscription_failure_cannot_stop_the_replacement_bridge(self):
        calls = self.pending_subscriptions()
        calls[0]["reply_handler"]()
        self.helper.on_bridge_status("no_ancs")
        self.helper.on_repair_timeout()
        self.send("retry_connection")
        calls[2]["reply_handler"]()
        calls[3]["reply_handler"]()
        session = self.status()["session"]
        calls[1]["error_handler"](RuntimeError("old subscription"))
        self.assertEqual(self.status()["state"], "connected")
        self.assertEqual(self.status()["session"], session)

    def test_forget_cannot_remove_a_replacement_phone_with_the_same_name(self):
        self.connect(A)
        delayed = self.request("forget")
        self.connect(B)
        with self.assertRaises(ValueError):
            self.worker.handle({"action": "forget", "address": A})
        self.helper.handle_line(delayed)
        self.remove.assert_not_called()
        self.config.clear.assert_not_called()
        self.assertEqual(self.status()["address"], B)
        self.send("forget")
        self.remove.assert_called_once_with(device(B))

    def test_failed_removal_stops_forwarding_and_keeps_a_retry_target(self):
        self.connect()
        bridge = self.helper.bridge
        self.remove.side_effect = [RuntimeError("refused"), None]
        self.send("forget")
        bridge.stop.assert_called_once()
        self.remove.assert_called_once_with(device(A))
        failed = self.status()
        self.assertNotIn(failed["state"], ("connected", "unpaired"))
        self.assertEqual(failed["address"], A)
        self.assertTrue(failed.get("error") or failed.get("reason"))
        self.send("forget")
        self.assertEqual(self.remove.call_args_list, [mock.call(device(A))] * 2)
        self.assertEqual(self.status()["state"], "unpaired")

    def test_each_refused_forget_leaves_an_addressed_retry_without_restarting(self):
        self.connect()
        self.remove.side_effect = [RuntimeError("refused"), RuntimeError("refused"), None]
        for attempt in (1, 2):
            self.send("forget")
            self.assertEqual(self.remove.call_count, attempt)
            self.assertEqual(self.status()["state"], "forget_failed")
            self.assertEqual(self.status()["address"], A)
            self.assertIsNone(self.helper.bridge)
        self.send("forget")
        self.assertEqual(self.remove.call_args_list, [mock.call(device(A))] * 3)
        self.assertEqual(self.status()["state"], "unpaired")

    def test_if_neither_removal_record_is_writable_the_worker_turns_off(self):
        self.connect()
        self.config.guard_removal.side_effect = PermissionError("read-only")
        self.config.save.side_effect = PermissionError("read-only")
        with tempfile.TemporaryDirectory() as root, mock.patch.object(iphone, "CONFIG", Path(root) / "iphone.json"), \
                mock.patch.object(iphone, "spawn_worker") as spawn, mock.patch.object(iphone, "ask") as ask:
            phone.write_json(iphone.CONFIG, {"enabled": True})
            self.send("forget")
            self.assertFalse(self.worker.refresh_settings())
            status = iphone.command({"action": "status"})
            self.assertFalse(status["enabled"])
            self.assertIn("Bluetooth settings", status["error"])
            spawn.assert_not_called()
            ask.assert_not_called()
        self.remove.assert_not_called()

    def forget_without_storage(self, root):
        self.worker.folder = Path(root)
        config = service.PhoneConfig(str(Path(root) / "frame-notify"))
        config.save(A, "Test phone")
        self.objects[device(A)][blue.DEVICE]["Paired"] = True
        self.helper.config = config
        self.helper.begin()
        self.helper.bridge.session = "before"
        self.helper.on_bridge_status("no_ancs")
        self.helper.on_repair_timeout()
        stale = self.request("retry_connection")
        self.helper.on_bridge_status("listening")
        with mock.patch.object(config, "guard_removal", side_effect=PermissionError()), \
                mock.patch.object(config, "save", side_effect=PermissionError()), \
                mock.patch.object(phone, "write_json", side_effect=PermissionError()):
            self.send("forget")
        self.assertEqual(self.status()["reason"], "unsaved")
        self.assertIsNone(self.helper.bridge)
        return stale

    def test_buffered_retry_cannot_undo_forget_when_every_write_failed(self):
        with tempfile.TemporaryDirectory() as root:
            retry = self.forget_without_storage(root)
            self.helper.bridge_factory.reset_mock()
            self.helper.handle_line(retry)
            self.helper.bridge_factory.assert_not_called()
            self.assertEqual(self.status()["reason"], "unsaved")
            self.send("forget")  # storage recovered, explicit removal remains possible
            self.remove.assert_called_once_with(device(A))
            self.assertEqual(self.status()["state"], "unpaired")

    def test_helper_exit_does_not_restart_forwarding_from_an_unrevoked_disk_record(self):
        with tempfile.TemporaryDirectory() as root:
            self.forget_without_storage(root)
            with mock.patch.object(iphone.os, "read", return_value=b""):
                self.assertFalse(self.worker.read_helper())
            with mock.patch.object(iphone, "runtime_dir", return_value=Path(root)), \
                    mock.patch.object(iphone, "STATE", Path(root)), mock.patch.object(iphone, "answers", return_value=False), \
                    mock.patch.object(iphone.os, "set_blocking"), mock.patch.object(iphone.subprocess, "Popen") as launch:
                self.worker.start_helper()
            launch.assert_not_called()
            self.assertEqual(self.status()["reason"], "unsaved")

    def test_fresh_worker_in_same_login_does_not_trust_the_unrevoked_record(self):
        with tempfile.TemporaryDirectory() as root:
            self.forget_without_storage(root)
            self.worker = iphone.Worker(self.display, folder=Path(root))
            with mock.patch.object(iphone, "runtime_dir", return_value=Path(root)), \
                    mock.patch.object(iphone, "STATE", Path(root)), mock.patch.object(iphone, "answers", return_value=False), \
                    mock.patch.object(iphone.os, "set_blocking"), mock.patch.object(iphone.subprocess, "Popen") as launch:
                self.worker.start_helper()
            launch.assert_not_called()
            self.assertEqual(self.status()["reason"], "unsaved")

    def test_unwritable_phone_record_cannot_reauthorize_forwarding_on_restart(self):
        with tempfile.TemporaryDirectory() as root:
            directory = str(Path(root) / "frame-notify")
            config = service.PhoneConfig(directory)
            config.save(A, "Test phone")
            self.objects[device(A)][blue.DEVICE]["Paired"] = True
            self.helper.config = config
            self.helper.begin()
            self.helper.bridge.session = "before"
            self.helper.on_bridge_status("listening")
            with mock.patch.object(config, "save", side_effect=PermissionError("read-only")):
                self.send("forget")
            failure = self.status()
            self.assertIsNone(self.helper.bridge)
            self.notify("RETIRED", session="before")
            self.display.poll()
            self.assertEqual(self.launched, [])

            # All in-memory state is lost. The original record can be read again.
            self.worker = iphone.Worker(phone.Display(start=mock.Mock()), folder=Path(root))
            self.worker.helper = mock.Mock(stdin=io.BytesIO())
            bridges = mock.Mock()
            self.helper = service.Service(self.helper.bus, mock.Mock(), self.helper.dbus, None,
                                          service.PhoneConfig(directory), self.emit, bridge_factory=bridges)
            self.helper.start()
            bridges.assert_not_called()
            self.assertEqual(failure["state"], "forget_failed")
            self.assertTrue(failure.get("reason"))
            self.assertNotEqual(failure["reason"], "remove_failed", "distinguish storage failure from Bluetooth refusal")
            self.assertEqual(self.status()["state"], "forget_failed")
            self.assertEqual(self.status()["address"], A)
            self.remove.assert_not_called()
            self.send("forget")
            self.remove.assert_called_once_with(device(A))
            self.assertEqual(self.status()["state"], "unpaired")
            self.assertIsNone(service.PhoneConfig(directory).load())

    def test_restart_after_failed_removal_does_not_reconnect(self):
        with tempfile.TemporaryDirectory() as directory:
            self.helper.config = service.PhoneConfig(directory)
            self.helper.config.save(A, "Test phone")
            self.objects[device(A)][blue.DEVICE]["Paired"] = True
            self.helper.begin()
            self.remove.side_effect = RuntimeError("refused")
            self.send("forget")
            self.helper.config = service.PhoneConfig(directory)
            self.helper.begin()
            self.assertIsNone(self.helper.bridge)
            self.assertEqual(self.status()["state"], "forget_failed")
            del self.objects[device(A)]  # removed in settings
            self.send("forget")
            self.assertIsNone(self.helper.config.load())
            self.assertEqual(self.status()["state"], "unpaired")

    def notify(self, marker, app_id="fixture", session=A):
        event = {"session": session, "type": "notification", "app": "Fixture", "app_id": app_id, "title": marker, "message": "BODY"}
        self.worker.notified(mock.Mock(recv=mock.Mock(return_value=json.dumps(event).encode() + b"\n")))

    def release(self, result="succeeded"):
        self.slot.poll.return_value = 0
        self.slot.communicate.return_value = (result, None)
        self.display.poll()
        self.now += self.display.RETRY + 1
        self.display.poll()

    def test_unreadable_shared_settings_cannot_expose_text_between_app_only_alerts(self):
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(phone, "CONFIG", Path(root) / "phone.json"), \
                mock.patch.object(iphone, "CONFIG", Path(root) / "iphone.json"):
            phone.write_json(phone.CONFIG, {"enabled": False, "privacy": "app"})
            phone.write_json(iphone.CONFIG, {"enabled": True})
            self.connect()

            def alert(marker):
                if self.worker.refresh_settings():
                    self.notify(marker)
                    self.release()

            read = Path.read_text

            def deny_shared(path, *args, **kwargs):
                if path == phone.CONFIG:
                    raise PermissionError("shared settings unavailable")
                return read(path, *args, **kwargs)

            alert("BEFORE")
            self.assertEqual(self.launched, ["Notification from Fixture"])
            with mock.patch.object(Path, "read_text", deny_shared):
                alert("DURING")
            alert("AFTER")
            self.assertIn(len(self.launched), (2, 3))  # suppression or app-only while uncertain
            self.assertEqual(set(self.launched), {"Notification from Fixture"})
            self.assertFalse(phone.read_config()["enabled"])

    def test_forget_retires_queued_text_calls_and_busy_retries(self):
        self.connect()
        self.notify("FIRST")
        self.display.poll()
        self.assertEqual(self.launched, ["Fixture: FIRST — BODY"])
        self.notify("NEXT")
        self.notify("CALL", iphone.CALLS)
        self.send("forget")
        self.assertEqual(self.status()["state"], "unpaired")
        self.release("KeyInUse")
        self.assertEqual(self.launched, ["Fixture: FIRST — BODY"])
        self.assertFalse(self.display.busy())

    def test_successful_overlay_cannot_release_queued_text_after_forget(self):
        self.connect()
        self.notify("FIRST")
        self.display.poll()
        self.notify("NEXT")
        self.send("forget")
        self.release()
        self.assertEqual(self.launched, ["Fixture: FIRST — BODY"])

    def test_late_arrival_from_a_retired_session_is_dropped(self):
        self.connect(A)
        self.send("forget")
        self.connect(B)
        self.notify("OLD", session=A)
        self.display.poll()
        self.assertEqual(self.launched, [])
        self.notify("NEW", session=B)
        self.display.poll()
        self.assertEqual(self.launched, ["Fixture: NEW — BODY"])

    def test_reject_withdraws_a_code_while_pairing_stays_open(self):
        self.display.add(False, "HELD")
        self.display.poll()
        self.open_pairing()
        self.prompt()
        self.send("reject")
        self.release()
        self.assertEqual(self.launched, ["HELD"])
        self.assertEqual(self.status()["state"], "pair_open")

    def test_cancel_withdraws_the_old_code_but_allows_a_later_one(self):
        self.display.add(False, "HELD")
        self.display.poll()
        self.open_pairing()
        self.prompt(B, "234567")
        self.send("cancel")
        self.release()
        self.assertEqual(self.launched, ["HELD"])
        self.open_pairing()
        self.prompt(A, "345678")
        self.display.poll()
        self.assertIn("345678", self.launched[-1])

    def test_expired_code_is_not_retried(self):
        self.open_pairing()
        self.prompt()
        self.display.poll()
        self.assertIn("012345", self.launched[0])
        self.session.on_prompt_timeout()
        self.release("KeyInUse")
        self.assertEqual(len(self.launched), 1)


@unittest.skipIf(phone.agent is None, "requires the Linux phone module")
class AndroidConsent(unittest.TestCase):
    def test_keyboard_can_use_the_daemon_again_after_the_conflict_clears(self):
        with mock.patch.object(phone.agent, "listening", return_value=True), \
                mock.patch.object(phone.agent, "port_holder", side_effect=["android", None]), \
                mock.patch.object(phone.subprocess, "Popen") as spawn:
            with self.assertRaises(phone.agent.PortTaken) as conflict:
                phone.agent.start_daemon()
            self.assertEqual(conflict.exception.holder, "android")
            phone.agent.start_daemon()
        spawn.assert_not_called()

    def test_status_reports_the_conflict_without_stopping_anything(self):
        with mock.patch.object(phone, "read_config", return_value={"enabled": True, "privacy": "app"}), \
                mock.patch.object(phone, "read_json", return_value={}), \
                mock.patch.object(phone, "worker_running", return_value=True), \
                mock.patch.object(phone, "snapshot", return_value={"daemon": False}), \
                mock.patch.object(phone.agent, "port_holder", return_value="android"), \
                mock.patch.object(phone.subprocess, "run") as run:
            out = phone.command({"action": "status"}, call=mock.Mock())
        self.assertEqual(out["blockedBy"], "android")
        run.assert_not_called()

    def test_stop_only_while_android_still_holds_the_port(self):
        for initial in (None, "other", "android"):
            with self.subTest(initial=initial):
                holder, stopped = initial, []

                def run(argv, **kwargs):
                    nonlocal holder
                    if argv[1] == "exec":
                        stopped.append(argv[2])
                        holder = None
                    return mock.Mock(stdout="lepton-1\nunrelated\n")

                with mock.patch.object(phone.agent, "port_holder", side_effect=lambda: holder), \
                        mock.patch.object(phone.subprocess, "run", run):
                    phone.close_android_app(wait=0)
                self.assertEqual(stopped, ["lepton-1"] if initial == "android" else [])

    def test_conflict_clearing_during_listing_cancels_even_an_unambiguous_close(self):
        with mock.patch.object(phone.agent, "port_holder", side_effect=["android", None]), \
                mock.patch.object(phone.subprocess, "run", return_value=mock.Mock(stdout="lepton-1\n")) as run:
            phone.close_android_app(wait=0)
        self.assertEqual([call.args[0][1] for call in run.call_args_list], ["ps"])

    def test_ambiguous_android_instances_require_manual_close_in_either_order(self):
        for blocker in ("lepton-1", "lepton-2"):
            with self.subTest(blocker=blocker):
                stopped = []

                def run(argv, **kwargs):
                    if argv[1] == "exec" and "force-stop" in " ".join(argv):
                        stopped.append(argv[2])
                    return mock.Mock(stdout="lepton-1\nunrelated\nlepton-2\n")

                def holder():
                    return None if blocker in stopped else "android"

                with mock.patch.object(phone.agent, "port_holder", side_effect=holder), \
                        mock.patch.object(phone.subprocess, "run", run):
                    try:
                        with self.assertRaisesRegex(RuntimeError, r"(?i)close"):
                            phone.close_android_app(wait=0)
                    finally:
                        self.assertEqual(stopped, [], "a global conflict cannot identify the right container")
