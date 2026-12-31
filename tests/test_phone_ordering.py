"""Reorder real phone settings commands against one synthetic headset."""
import sandbox  # noqa: F401
import contextlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_phone import FakeBus, PHONE, phone
import frame_iphone as iphone


@unittest.skipUnless(sys.platform.startswith("linux"), "on-headset configuration lock")
class PrivacyOrdering(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name)
        self.bus = FakeBus()
        self.ensure_daemon = phone.agent.ensure_daemon
        for module, name, value in (
                (phone, "CONFIG", home / "phone.json"), (phone, "STATE", home / "android"),
                (phone, "worker_running", lambda: False), (phone, "spawn_worker", mock.Mock()),
                (phone.agent, "BASE", home / "kde"), (phone.agent, "ensure_daemon", mock.Mock()),
                (phone.agent, "tidy_incoming", mock.Mock()), (phone.agent, "port_holder", lambda: None),
                (iphone, "CONFIG", home / "iphone.json"), (iphone, "answers", lambda *_: False),
                (iphone, "runtime_dir", lambda: home), (iphone, "ask", lambda *_: {"state": "connected"})):
            patcher = mock.patch.object(module, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.android = lambda body: phone.command(phone.validate(body), call=self.bus.call)
        self.ios = lambda body: iphone.command(iphone.validate(body))

    def display(self, command):
        launched = []
        display = phone.Display(start=lambda text: launched.append(text) or mock.Mock())
        if command == self.ios:
            worker = iphone.Worker(display, folder=phone.CONFIG.parent)
            worker.state = {"state": "connected", "session": "test"}
            self.assertTrue(worker.refresh_settings())
            event = {"type": "notification", "session": "test", "app": "Fixture", "title": "TITLE", "message": "BODY"}
            worker.notified(mock.Mock(recv=mock.Mock(return_value=json.dumps(event).encode() + b"\n")))
        else:
            self.bus.notifications[PHONE, "1"] = {"appName": "Fixture", "title": "TITLE", "text": "BODY", "silent": False}
            forwarder = phone.Forwarder(self.bus.call, privacy=phone.read_config()["privacy"])
            for message in forwarder.handle(phone.device_path(PHONE) + "/notifications", phone.NOTIFICATIONS,
                                            "notificationPosted", ("1",)):
                display.add(*message)
        display.poll()
        return launched

    @staticmethod
    def full(snapshot):
        return {"action": "options", "privacy": "full", "privacyRevision": snapshot.get("privacyRevision")}

    def assert_rejected(self, command, delayed):
        try:
            command(delayed)
        except (RuntimeError, ValueError):
            rejected = True
        else:
            rejected = False
        self.assertEqual(self.display(command), ["Notification from Fixture"])
        self.assertEqual(json.loads(phone.CONFIG.read_text())["privacy"], "app")
        self.assertTrue(rejected, "a stale or unversioned disclosure must report a conflict")

    def test_lost_full_write_cannot_commit_after_a_same_value_app_confirmation(self):
        for command in (self.android, self.ios):
            with self.subTest(transport="ios" if command == self.ios else "android"):
                activation = command({"action": "enable", "privacy": "app"})
                delayed = self.full(activation)
                command({"action": "options", "privacy": "app"})
                self.assertEqual(self.display(command), ["Notification from Fixture"])
                self.assert_rejected(command, delayed)

    def test_disabled_android_retry_error_cannot_veto_iphone_confirmation(self):
        self.android({"action": "enable", "privacy": "app"})
        conflict = str(phone.agent.PortTaken("android"))
        self.bus.up = False

        def disable_during_retry(_):
            self.assertEqual(self.android({"action": "status"})["error"], conflict)
            self.android({"action": "disable"})
            holder.return_value = None

        with mock.patch.object(phone.agent, "listening", return_value=True), \
                mock.patch.object(phone.agent, "port_holder", return_value="android") as holder, \
                mock.patch.object(phone, "worker_running", return_value=True), \
                mock.patch.object(phone, "IconKeeper", side_effect=OSError), \
                mock.patch.object(phone.time, "sleep", disable_during_retry):
            phone.forward(self.bus.call, phone.Display(start=mock.Mock()), monitor=None)

        self.assertEqual(phone.read_json(phone.STATE / "state.json")["error"], conflict)
        revision = self.ios({"action": "enable", "privacy": "app"})["privacyRevision"]
        for _ in range(2):
            saved = self.ios({"action": "options", "privacy": "app"})
            self.assertNotEqual(saved["privacyRevision"], revision)
            revision = saved["privacyRevision"]
            android = self.android({"action": "status"})
            ios = self.ios({"action": "status"})
            self.assertFalse(android["enabled"] or android["worker"] or android["blockedBy"])
            self.assertTrue(ios["enabled"])
            for status in (android, ios):
                self.assertIsNone(status["error"])
                self.assertEqual((status["privacy"], status["privacyRevision"]), ("app", revision))
            self.assertEqual(self.display(self.ios), ["Notification from Fixture"])

    def test_active_android_worker_still_reports_its_delivery_error(self):
        self.android({"action": "enable", "privacy": "app"})
        phone.write_json(phone.STATE / "state.json", {"heartbeat": phone.time.time(), "error": "Display unavailable"})
        with mock.patch.object(phone, "worker_running", return_value=True):
            self.assertEqual(self.android({"action": "status"})["error"], "Display unavailable")

    def test_other_window_full_then_app_invalidates_the_original_activation(self):
        for first, second in ((self.ios, self.android), (self.android, self.ios)):
            with self.subTest(first="ios" if first == self.ios else "android"):
                second({"action": "enable", "privacy": "app"})
                held = first({"action": "enable", "privacy": "app"})
                second(self.full(second({"action": "status"})))
                self.assertEqual(self.display(first), ["Fixture: TITLE — BODY"])
                second({"action": "options", "privacy": "app"})
                self.assert_rejected(first, self.full(held))

    def test_legacy_requests_can_restrict_but_cannot_silently_disclose_or_replay(self):
        for command in (self.android, self.ios):
            with self.subTest(transport="ios" if command == self.ios else "android"):
                enabled = command({"action": "enable", "privacy": "full"})
                self.assert_rejected(command, {"action": "options", "privacy": "full"})
                request = self.full(enabled)
                command(request)
                self.assertEqual(self.display(command), ["Fixture: TITLE — BODY"])
                command({"action": "options", "privacy": "app"})
                self.assert_rejected(command, request)

    def test_app_confirmation_while_waiting_for_the_write_lock_wins(self):
        request = self.full(self.ios({"action": "enable", "privacy": "app"}))
        lock = phone.changing_config

        @contextlib.contextmanager
        def intervening_writer():
            with mock.patch.object(phone, "changing_config", lock):
                self.android({"action": "options", "privacy": "app"})
            with lock():
                yield

        with mock.patch.object(phone, "changing_config", intervening_writer):
            self.assert_rejected(self.ios, request)

    def test_activation_status_cannot_return_an_intervening_writers_revision(self):
        for module, command, other in ((iphone, self.ios, self.android), (phone, self.android, self.ios)):
            with self.subTest(module=module.__name__):
                original = module.status

                def delayed_status(*args):
                    other({"action": "options", "privacy": "app"})
                    return original(*args)

                with mock.patch.object(module, "status", delayed_status), self.assertRaises(RuntimeError):
                    command({"action": "enable", "privacy": "app"})
                self.assertEqual(self.display(command), ["Notification from Fixture"])

    def test_two_successive_full_writes_cannot_reuse_the_same_confirmation(self):
        request = self.full(self.ios({"action": "enable", "privacy": "app"}))
        self.ios(request)
        with self.assertRaises(RuntimeError):
            self.ios(request)

    def test_old_enable_request_cannot_gain_fresh_authority_after_an_intervening_write(self):
        initial = self.ios({"action": "enable", "privacy": "app"})
        self.ios({"action": "options", "privacy": "app"})
        with self.assertRaises(RuntimeError):
            self.android({"action": "enable", "privacy": "app", "privacyRevision": initial["privacyRevision"]})
        self.assertFalse(phone.read_config()["enabled"])
        self.assertEqual(self.display(self.ios), ["Notification from Fixture"])

    def test_legacy_full_is_not_a_grant_even_after_rewriting_android_settings(self):
        self.ios({"action": "enable", "privacy": "app"})
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                # The prior Android helper replaces the entire shared file.
                phone.write_json(phone.CONFIG, {"enabled": enabled, "privacy": "full"})
                self.assertEqual(self.display(self.ios), ["Notification from Fixture"])
                if enabled:
                    self.assertEqual(self.display(self.android), ["Notification from Fixture"])
                self.assertEqual(phone.read_config()["enabled"], enabled)
                self.android({"action": "disable"})
                self.assertEqual(self.display(self.ios), ["Notification from Fixture"])
                fresh = self.ios({"action": "options", "privacy": "app"})
                self.ios(self.full(fresh))
                self.assertEqual(self.display(self.ios), ["Fixture: TITLE — BODY"])

    @contextlib.contextmanager
    def daemon(self, *, running=False, during_start=None):
        agent = phone.agent
        root = phone.CONFIG.parent / "root"
        executable = root / "usr/lib/kdeconnectd"
        executable.parent.mkdir(parents=True)
        executable.touch()
        proc = mock.Mock()
        proc.poll.return_value = None

        def launch(*args, **kwargs):
            if during_start:
                during_start()
            return proc

        with mock.patch.multiple(agent, ROOT=root, SYSTEM_DAEMON=root / "missing", installed=lambda _: True,
                                 ensure_daemon=self.ensure_daemon, stop_daemon=mock.Mock()), \
                mock.patch.object(agent.subprocess, "Popen", side_effect=launch) as popen, \
                mock.patch.object(agent, "listening", side_effect=lambda: running or popen.called):
            yield popen, proc

    def activation(self):
        state = self.ios({"action": "options", "privacy": "app"})
        return {"action": "enable", "privacy": "app", "privacyRevision": state["privacyRevision"]}

    def test_stale_enable_does_not_even_start_kde_connect(self):
        request = self.activation()
        self.ios({"action": "options", "privacy": "app"})
        with self.daemon() as (launch, _):
            with self.assertRaises(RuntimeError):
                self.android(request)
            launch.assert_not_called()
            phone.agent.tidy_incoming.assert_called_once()
            phone.spawn_worker.assert_not_called()

    def test_revision_change_during_start_stops_only_the_new_unused_process(self):
        request = self.activation()
        with self.daemon(during_start=self.activation) as (launch, proc):
            with self.assertRaises(RuntimeError):
                self.android(request)
            launch.assert_called_once()
            proc.terminate.assert_called_once()
            phone.agent.stop_daemon.assert_not_called()
            phone.spawn_worker.assert_not_called()
            self.assertFalse(phone.read_config()["enabled"])

    def test_first_start_can_roll_back_when_daemon_directory_becomes_read_only(self):
        request = self.activation()
        base = phone.agent.BASE
        self.assertFalse((base / "clients.lock").exists())

        def conflict():
            self.activation()  # new app-only confirmation while the daemon starts
            base.chmod(0o500)

        with self.daemon(during_start=conflict) as (launch, proc):
            try:
                with self.assertRaisesRegex(RuntimeError, "setting changed"):
                    self.android(request)
            finally:
                base.chmod(0o700)
            launch.assert_called_once()
            proc.terminate.assert_called_once()
            phone.agent.stop_daemon.assert_not_called()
            phone.spawn_worker.assert_not_called()
            self.assertFalse(phone.read_config()["enabled"])

    def test_no_launch_if_rollback_cannot_be_prepared(self):
        request = self.activation()
        base = phone.agent.BASE
        base.mkdir(parents=True)
        # Startup could still write to existing files, but cannot create clients.lock.
        for name in ("daemon.lock", "kdeconnectd.log"):
            (base / name).touch()
        with self.daemon() as (launch, _):
            base.chmod(0o500)
            try:
                with self.assertRaises(PermissionError):
                    self.android(request)
            finally:
                base.chmod(0o700)
            launch.assert_not_called()
            phone.agent.tidy_incoming.assert_called_once()

    def test_rollback_error_does_not_replace_the_revision_conflict(self):
        request = self.activation()
        with self.daemon(during_start=self.activation) as (_, proc):
            proc.terminate.side_effect = PermissionError("cannot terminate")
            with self.assertRaisesRegex(RuntimeError, "setting changed") as conflict:
                self.android(request)
            self.assertIsInstance(conflict.exception.__cause__, PermissionError)
            phone.agent.tidy_incoming.assert_called_once()

    def test_other_client_keeps_daemon_if_enable_loses_its_revision(self):
        request = self.activation()
        with self.daemon(during_start=self.activation) as (launch, proc):
            with phone.agent.holding_daemon():
                with self.assertRaises(RuntimeError):
                    self.android(request)
                launch.assert_called_once()
                proc.terminate.assert_not_called()
                phone.agent.stop_daemon.assert_not_called()
            phone.agent.stop_daemon.assert_called_once()

    def test_failed_commit_preserves_existing_listener(self):
        request = self.activation()
        with self.daemon(running=True) as (launch, _), mock.patch.object(phone, "write_json", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.android(request)
            launch.assert_not_called()
            phone.agent.stop_daemon.assert_not_called()

    def test_success_hands_daemon_to_worker(self):
        request = self.activation()
        with self.daemon() as (launch, proc):
            self.assertTrue(self.android(request)["enabled"])
            launch.assert_called_once()
            proc.terminate.assert_not_called()
            phone.spawn_worker.assert_called_once()

    def test_existing_phone_owner_keeps_new_daemon_during_a_failed_reenable(self):
        self.android({"action": "enable", "privacy": "app"})
        request = self.activation()
        with self.daemon(during_start=self.activation) as (launch, proc):
            with self.assertRaises(RuntimeError):
                self.android(request)
            launch.assert_called_once()
            proc.terminate.assert_not_called()
            self.assertTrue(phone.read_config()["enabled"])

    def test_start_timeout_reaps_only_the_failed_process(self):
        request = self.activation()
        with self.daemon() as (launch, proc), mock.patch.object(phone.agent, "listening", return_value=False), \
                mock.patch.object(phone.agent.time, "sleep"):
            with self.assertRaisesRegex(RuntimeError, "didn't start"):
                self.android(request)
            launch.assert_called_once()
            proc.terminate.assert_called_once()
            phone.agent.stop_daemon.assert_not_called()
            self.assertFalse(phone.read_config()["enabled"])
            phone.agent.tidy_incoming.assert_called_once()

    def test_storage_failure_after_launch_reaps_unused_daemon(self):
        request = self.activation()
        with self.daemon() as (launch, proc), mock.patch.object(phone, "write_json", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                self.android(request)
            launch.assert_called_once()
            proc.terminate.assert_called_once()
            phone.spawn_worker.assert_not_called()
