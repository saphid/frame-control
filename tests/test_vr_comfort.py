"""Read-only SteamVR shortcuts and the bounded, background Room View check."""
import sandbox  # noqa: F401
import contextlib
import ctypes
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_vr as vr
import server


def source(path, gesture, action):
    return {'mode': 'button', 'path': path, 'inputs': {gesture: {'output': action}}}


class Comfort(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        patch = mock.patch.multiple(vr, STEAMVR=self.root, ROOT=self.root / 'no-writes')
        patch.start()
        self.addCleanup(patch.stop)
        self.config = self.root / 'resources/config'
        self.config.mkdir(parents=True)
        self.manifest = self.config / 'vrcompositor_actions.json'
        self.manifest.write_text(json.dumps({
            'actions': [{'name': name, 'type': 'boolean', 'scope': 'global'} for name in
                        ('/actions/system/in/ToggleRoomView', '/actions/quickrecenter/in/Recenter',
                         '/actions/system/in/OpenDashboard')],
            'default_bindings': [{'controller_type': 'gamepad', 'binding_url': 'vrcompositor_bindings_gamepad.json'}]
        }))

    def install(self, device, bindings):
        name = f'vrcompositor_bindings_{device}.json'
        directory = self.config
        if device != 'gamepad':
            directory = self.root / 'drivers' / device / 'resources/input'
            directory.mkdir(parents=True, exist_ok=True)
            profile = 'input_profile.json' if device == 'frame_hmd' else 'frame_controller_profile.json'
            (directory / profile).write_text(json.dumps({
                'controller_type': device,
                'input_source': {'/input/system': {'type': 'button', 'click': True}},
                'default_bindings': [{'app_key': vr.COMPOSITOR, 'binding_url': name}]
            }))
        path = directory / name
        path.write_text(json.dumps({'controller_type': device, 'app_key': vr.COMPOSITOR, 'bindings': bindings}))
        return path

    def check(self, answer=True):
        result = vr.dispatch({'action': 'comfort-check'})
        self.assertFalse(vr.ROOT.exists())
        return {k for k, v in result.items() if v is answer}

    def install_all(self):
        """Every device, with the defaults SteamVR ships."""
        hands = ['/user/hand/left/input/system', '/user/hand/right/input/system']
        self.install('frame_hmd', {'/actions/system': {'sources': [source('/user/head/input/system', 'double', vr.ROOM_VIEW)]}})
        self.install('gamepad', {'/actions/system': {'sources': [source('/user/gamepad/input/back', 'double', vr.ROOM_VIEW)]}})
        return self.install('frame_controller', {
            '/actions/quickrecenter': {'sources': [source(p, 'long', vr.RECENTER) for p in hands]},
            '/actions/system': {'sources': [source(p, 'double', vr.ROOM_VIEW) for p in hands]}})

    def test_default_shortcuts_must_match_profile_action_and_physical_button(self):
        self.assertEqual(self.check(), set())
        head = source('/user/head/input/system', 'double', vr.ROOM_VIEW)
        head['mode'] = 'complex_button'
        head['inputs']['single'] = {'output': '/actions/system/in/opendashboard'}
        path = self.install('frame_hmd', {'/actions/system': {'sources': [head]}})
        pad = source('/user/gamepad/input/back', 'double', vr.ROOM_VIEW)
        self.install('gamepad', {'/actions/system': {'sources': [pad]}})
        self.assertEqual(self.check(), {'headsetDouble', 'headsetDashboard', 'gamepadDouble'})
        profile = path.parent / 'input_profile.json'
        doc = json.loads(profile.read_text())
        doc['input_source']['/input/system']['click'] = False
        profile.write_text(json.dumps(doc))
        self.assertEqual(self.check(), {'gamepadDouble'})
        head['path'] = '/user/head/input/volume_up'
        self.install('frame_hmd', {'/actions/system': {'sources': [head]}})
        self.assertEqual(self.check(), {'gamepadDouble'})
        for invalid in ('{', '[]', '{"actions":[null,1]}', '{"actions":false}'):
            self.manifest.write_text(invalid)
            self.assertEqual(self.check(), set())

    def test_what_cannot_be_read_is_not_called_unbound(self):
        every = {'headsetDouble', 'headsetDashboard', 'gamepadDouble', 'leftDouble', 'rightDouble', 'leftHold', 'rightHold'}
        headset, hands = {'headsetDouble', 'headsetDashboard'}, {'leftDouble', 'rightDouble', 'leftHold', 'rightHold'}
        controller = self.install_all()
        self.assertEqual((self.check(), self.check(False)), (every - {'headsetDashboard'}, {'headsetDashboard'}))
        inputs = self.root / 'drivers/frame_hmd/resources/input'
        bindings = inputs / 'vrcompositor_bindings_frame_hmd.json'
        two = json.loads(bindings.read_text())
        two['bindings']['/actions/system']['sources'] *= 2
        shape = json.loads(bindings.read_text())
        shape['bindings']['/actions/system']['sources'] = {'a': 1}
        for path, damaged, unread in (
                (bindings, None, headset), (bindings, '{"app_key"', headset), (bindings, json.dumps(two), headset),
                (bindings, json.dumps(shape), headset), (inputs / 'input_profile.json', None, headset),
                (inputs / 'input_profile.json', '{}', headset), (controller, '\ufeff{}', hands),
                (self.manifest, None, every), (self.manifest, self.manifest.read_text()[:99], every)):
            with self.subTest(path=path.name, damaged=damaged):
                before = path.read_text()
                path.unlink() if damaged is None else path.write_text(damaged, encoding='utf-8')
                self.assertEqual(self.check(None), unread)
                self.assertEqual(self.check(), every - unread - {'headsetDashboard'})
                path.write_text(before)
        shutil.rmtree(self.root)
        self.assertEqual(self.check(None), every)

    def test_controller_hold_is_independent_of_room_view_and_each_hand_answers(self):
        hands = ['/user/hand/left/input/system', '/user/hand/right/input/system']
        recenter = [source(p, 'long', vr.RECENTER) for p in hands]
        bindings = {'/actions/quickrecenter': {'sources': recenter},
                    '/actions/system': {'sources': [source(p, 'double', vr.ROOM_VIEW) for p in hands]}}
        self.install('frame_controller', bindings)
        self.assertEqual(self.check(), {'leftHold', 'rightHold', 'leftDouble', 'rightDouble'})
        recenter.pop()
        self.install('frame_controller', bindings)
        self.assertEqual(self.check(), {'leftHold', 'leftDouble', 'rightDouble'})
        self.assertEqual(self.check(False), {'rightHold'})

    def test_server_runs_read_only_payload_and_refuses_writes_before_ssh(self):
        def local_ssh(cmd, *, stdin, timeout):
            self.assertEqual(cmd, 'timeout 15 python3 -')  # it ends on the headset too
            return subprocess.check_output([sys.executable, '-I', '-'], input=stdin, text=True, timeout=timeout)

        with mock.patch.object(server, 'ssh', side_effect=local_ssh) as ssh:
            for action in ('recenter', 'adjust', 'restore', 'toggle-room-view', 'set-binding'):
                with self.assertRaises(server.Failure):
                    server.vr({'action': action})
            ssh.assert_not_called()
            self.assertIn('headsetDouble', server.vr({'action': 'comfort-check'}))
        self.assertFalse((Path.home() / '.local/share/frame-control/vr').exists())

    def listen(self, events):
        queue = iter(events)

        def poll(ptr, size):
            self.assertEqual(size, 60)
            event = next(queue, None)
            if event is None:
                return False
            ptr._obj.kind, ptr._obj.age = event if isinstance(event, tuple) else (event, 0)
            return True

        clock = iter(range(100))
        with mock.patch.object(vr, 'OpenVR') as runtime, mock.patch.object(vr.time, 'sleep'), \
             mock.patch.object(vr.time, 'monotonic', side_effect=lambda: next(clock) / 4), \
             contextlib.redirect_stdout(io.StringIO()) as said:
            function = runtime.return_value.__enter__.return_value.function
            function.return_value = poll
            result = vr.dispatch({'action': 'room-view-test'})
            function.assert_called_once_with('IVRSystem_026', 30, ctypes.c_bool, ctypes.POINTER(vr._Event), ctypes.c_uint32)
            runtime.return_value.__exit__.assert_called_once()
        self.assertFalse(vr.ROOT.exists())
        self.said = said.getvalue().splitlines()
        return result

    def test_only_one_ordered_cycle_without_dashboard_is_a_match(self):
        self.assertEqual(self.listen([526, 527]), {'result': 'cycle'})
        self.assertEqual(self.listen([(526, 100), 804, 200])['result'], 'unknown')
        for events in ([526], [527, 526], [526, 526], [526, 527, 526], [502], [526, 527, 502]):
            with self.subTest(events=events):
                self.assertEqual(self.listen(events)['result'], 'unexpected')

    def test_runtime_failure_and_retry_do_not_reuse_results(self):
        with mock.patch.object(vr, 'OpenVR', side_effect=OSError('offline')):
            self.assertEqual(vr.room_view_test(), {'result': 'unavailable'})
        self.assertEqual(self.listen([526, 700])['result'], 'unavailable')
        self.assertEqual(self.listen([])['result'], 'unknown')
        self.assertEqual(self.listen([526, 527])['result'], 'cycle')

    def test_it_says_how_long_it_listens_only_while_it_does(self):
        self.listen([])
        self.assertEqual(self.said, [f'left {n}' for n in range(11, -1, -1)])
        with mock.patch.object(vr, 'OpenVR', side_effect=RuntimeError('SteamVR unavailable (init 121)')), \
             contextlib.redirect_stdout(io.StringIO()) as said:
            self.assertEqual(vr.room_view_test(), {'result': 'unavailable'})
        self.assertEqual(said.getvalue(), '')

    def test_another_steamvr_version_is_not_called_stopped(self):
        with mock.patch.object(vr, 'OpenVR') as runtime:
            runtime.return_value.__exit__.return_value = False
            runtime.return_value.__enter__.return_value.function.side_effect = RuntimeError('IVRSystem_026 unavailable (105)')
            self.assertEqual(vr.room_view_test(), {'result': 'unsupported'})
        with mock.patch.object(vr, 'OpenVR', side_effect=AttributeError('undefined symbol: VR_InitInternal2')):
            self.assertEqual(vr.room_view_test(), {'result': 'unsupported'})


class RoomViewJob(unittest.TestCase):
    """The check as the page starts and follows it, with this computer in place of the headset."""

    def setUp(self):
        self.commands = []
        for name, value in (('_record_channel', self.channel), ('ensure_master', lambda: None)):
            patch = mock.patch.object(server, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def channel(self, command, stderr, run=None):
        self.commands.append(command)
        proc = subprocess.Popen(run or [sys.executable, '-I', '-'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr)
        self.addCleanup(server._kill_proc, proc)
        server._live_tunnels.add(proc)
        self.proc = proc
        return proc

    def follow(self, job, until=lambda j: j['done']):
        for _ in range(1200):
            state = server.job_status('id=' + job)
            if until(state):
                return state
            time.sleep(.025)
        self.fail(f'still {state}')

    def test_the_page_hears_each_second_that_the_headset_listens(self):
        with tempfile.TemporaryDirectory() as tmp:
            go = Path(tmp) / 'go'
            script = f"""import os, time
def wait(n):
    while not os.path.exists({str(go)!r} + str(n)): time.sleep(.01)
wait(1); print('left 11', flush=True)
wait(2); print('left 10', flush=True)
wait(3); print('{{"result": "cycle"}}')
"""
            job = server.start_job('Check', lambda report: server._room_view_check(script, report), progress=True)['job']
            time.sleep(.2)
            self.assertNotIn('left', server.job_status('id=' + job))
            for n, left in ((1, 11), (2, 10)):
                Path(str(go) + str(n)).touch()
                self.follow(job, lambda j: j.get('left') == left)
            Path(str(go) + '3').touch()
            self.assertEqual(self.follow(job)['result'], {'result': 'cycle'})
        self.assertNotIn(self.proc, server._live_tunnels)

    def test_a_second_check_waits_for_the_first(self):
        script = "import sys, time\nprint('left 11', flush=True)\ntime.sleep(60)"
        first = server.start_job('Check', lambda report: server._room_view_check(script, report), progress=True)['job']
        self.follow(first, lambda j: 'left' in j)
        self.assertIn('already running', self.follow(server.vr({'action': 'room-view-test'})['job'])['error'])
        self.assertEqual(len(self.commands), 1)
        self.proc.kill()
        self.assertTrue(self.follow(first)['error'])
        # Then it runs. This computer has no SteamVR, and the real script says so.
        done = self.follow(server.vr({'action': 'room-view-test'})['job'])
        self.assertEqual((done['error'], done['result']), (None, {'result': 'unavailable'}))

    @unittest.skipUnless(os.name == 'posix' and shutil.which('timeout'), 'needs timeout, as on the headset')
    def test_a_stuck_steamvr_ends_on_the_headset_by_itself(self):
        script = 'import os, time\nprint("pid", os.getpid(), flush=True)\ntime.sleep(60)'
        with tempfile.TemporaryFile() as errors, mock.patch.object(server, 'ROOM_VIEW_LIMIT', 1), \
             mock.patch.object(server, '_record_channel', lambda command, stderr: self.channel(command, stderr, ['sh', '-c', command])):
            with self.assertRaisesRegex(server.Failure, 'took too long'):
                server._room_view_check(script, lambda *a, **k: None)
            # The same command, with nobody left to stop it.
            proc = self.channel(self.commands[-1], errors, ['sh', '-c', self.commands[-1]])
            out = proc.communicate(script.encode(), timeout=20)[0]
        with self.assertRaises(ProcessLookupError):
            os.kill(int(out.split()[1]), 0)

    def test_a_silent_connection_and_a_lost_one_say_so(self):
        # ssh gets ten seconds more than the headset: here that leaves one.
        started = time.monotonic()
        with mock.patch.object(server, 'ROOM_VIEW_LIMIT', -9), self.assertRaisesRegex(server.Failure, 'Timed out talking to'):
            server._room_view_check('import time; time.sleep(40)', None)
        self.assertLess(time.monotonic() - started, 30)
        with self.assertRaisesRegex(server.Failure, 'port 22: No route to host'):
            server._room_view_check("import sys; sys.exit('ssh: connect to host x port 22: No route to host')", None)
        self.assertFalse(server._room_view_lock.locked())
