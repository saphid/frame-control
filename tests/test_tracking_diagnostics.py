"""Read-only tracking diagnostics, with synthetic poses and a native OpenXR stub."""
import sandbox  # noqa: F401
import ctypes
from contextlib import ExitStack
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ui'))
import frame_tracking as tracking
import server


class Devices(unittest.TestCase):
    def observe(self, missing=False, loss=None, room=None):
        samples = iter(range(20))

        def read(origin, prediction, poses, count):
            self.assertEqual((origin, prediction, count), (1, 0, 64))
            i = next(samples)
            for p in poses[1:3]:
                p.connected = p.valid = True
                p.result = 200
                p.matrix[3] = i / 100
            poses[2].matrix[7] = i / 1000
            if i == loss:
                poses[2].result = 201
        with mock.patch.object(tracking.time, 'sleep'):
            return tracking.observe_devices(read, {1: 2, 2: 0 if missing else 3}.get, room)

    def test_missing_interrupted_and_stationary_pair_movement_are_distinct(self):
        self.assertEqual(ctypes.sizeof(tracking.Pose), 80)
        self.assertEqual(self.observe(missing=True), dict(
            devices=[dict(slot=1, kind='controller', state='tracked')], pairs=[], room=None))
        self.assertEqual(self.observe(loss=19)['devices'][1]['state'], 'out of range')
        self.assertEqual(self.observe(loss=10)['pairs'], [])
        recovered = self.observe(room=lambda: 101)
        self.assertEqual(recovered['room'], 101)
        self.assertEqual(recovered['pairs'], [dict(controller=1, tracker=2, mm=19)])
        self.assertIsNone(self.observe()['room'])

    def test_tracker_deadlines_include_read_latency_and_reject_stalls(self):
        def observe(stall):
            now = 0
            reads = []

            def sleep(seconds):
                nonlocal now
                now += round(seconds * 1e9)

            def read(origin, prediction, poses, count):
                reads.append(now)
                sleep(stall if len(reads) == 1 else .04)
                for pose in poses[1:3]:
                    pose.connected = pose.valid = True
                    pose.result = 200
                poses[2].matrix[3] = .1 if now > 2_000_000_000 else 0

            with mock.patch.object(tracking.time, 'sleep', sleep), \
                    mock.patch.object(tracking.time, 'monotonic_ns', lambda: now):
                result = tracking.observe_devices(read, {1: 2, 2: 3}.get, lambda: 1)
            self.assertLess(max(reads), 2_000_000_000)
            return result

        stalled = observe(1.2)
        self.assertIn('incomplete', stalled['error'])
        self.assertFalse(stalled.get('pairs'))
        self.assertEqual(observe(.04)['pairs'][0]['mm'], 0)

    def test_stopped_steamvr_does_not_attempt_openxr(self):
        def stopped(err, mode, startup):
            self.assertEqual(mode, 3)
            err._obj.value = 1
        with mock.patch.object(tracking.C, 'CDLL') as load:
            load.return_value.VR_InitInternal2.side_effect = stopped
            self.assertIn('error', tracking.diagnose(True))
            load.assert_called_once()

    def test_reject_without_explicit_consent_then_run_streamed_helper(self):
        endpoint = server.POST['/api/tracking']
        with mock.patch.object(server, 'ssh') as ssh:
            for body in ({}, {'action': 'calibrate'}, {'action': 'hands'}, {'action': 'hands', 'consent': 1},
                         {'action': 'hands', 'consent': False}, {'action': 'check', 'camera': True}):
                with self.assertRaises(server.Failure) as raised:
                    endpoint(body)
                self.assertEqual(raised.exception.status, 400)
            ssh.assert_not_called()
            ssh.return_value = '{"xr":{"problem":"busy"}}'
            self.assertEqual(endpoint(dict(action='hands', consent=True))['xr']['problem'], 'busy')
            self.assertEqual(ssh.call_args.args[0], 'timeout 22 python3 - hands')

        def offline(cmd, *, stdin, timeout):
            self.assertEqual(cmd, 'timeout 22 python3 - check')
            return subprocess.run([sys.executable, '-', 'check'], text=True, check=True, timeout=timeout,
                                  input=stdin.replace(tracking.LIB, '/nonexistent/'), capture_output=True).stdout
        with mock.patch.object(server, 'ssh', side_effect=offline):
            result = endpoint(dict(action='check'))
        self.assertIn('unavailable', result['error'])
        self.assertTrue(result['appVersion'])


@unittest.skipUnless(sys.platform.startswith('linux') and shutil.which('cc'), 'Linux OpenXR ABI')
class OpenXR(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        lib = str(Path(tmp.name) / 'xr.so')
        subprocess.run(['cc', '-shared', '-fPIC', '-I', str(ROOT / 'frame/openxr-compat/vendor'),
                        str(ROOT / 'tests/tracking_xr.c'), '-o', lib], check=True)
        cls.xr = ctypes.CDLL(lib)

    def run_xr(self, mode, measure=True, interval=40_000_000):
        self.xr.scenario(mode)
        clock = iter(range(0, 30_000_000_000, interval))
        with ExitStack() as stack, mock.patch.object(tracking.time, 'sleep'), \
                mock.patch.object(tracking.time, 'monotonic_ns', side_effect=clock):
            result = tracking.openxr(self.xr, measure, stack)
        self.assertEqual(self.xr.counts(), 102 if measure and result['timing'] else 1)
        return result

    def test_capability_is_not_consent_and_missing_api_is_not_unsupported_hardware(self):
        self.assertEqual(self.run_xr(0, False), dict(version='2.19.1', eye=True, hand=True, timing=True))
        self.assertIsNone(self.run_xr(1)['eye'])
        self.assertIsNone(self.run_xr(1)['hand'])
        self.assertFalse(self.run_xr(2)['timing'])
        self.assertIs(self.run_xr(3)['hand'], False)

    def test_no_focus_focus_loss_or_error_discard_partial_samples_and_can_retry(self):
        for mode in (4, 5, 6):
            data = self.run_xr(mode)
            self.assertIn('problem', data)
            self.assertNotIn('hands', data)
        stalled = self.run_xr(0, interval=500_000_000)
        self.assertIn('stalled', stalled['problem'])
        self.assertNotIn('hands', stalled)
        complete = self.run_xr(0)
        self.assertEqual(complete['intervalMs'], 40)
        left, right = complete['hands']
        self.assertEqual(left, dict(firstMs=40, drops=2, lastGapMs=80, stillLost=True, meanStepMm=2))
        self.assertEqual(right, dict(firstMs=None, drops=0, lastGapMs=None, stillLost=False, meanStepMm=None))

    def test_present_at_start_is_distinct_from_no_data(self):
        hand = tracking.Hand()
        hand.sample(0, (1, 2, 3))
        self.assertEqual(hand.summary()['firstMs'], 0)
        self.assertIsNone(hand.summary()['lastGapMs'])
        self.assertIsNone(hand.summary()['meanStepMm'])

    def test_local_origin_change_discards_run_but_stage_change_is_unrelated(self):
        interrupted = self.run_xr(7)
        self.assertNotIn('hands', interrupted)
        self.assertIn('origin', interrupted['problem'])
        self.assertEqual(self.run_xr(8)['hands'][0]['meanStepMm'], 2)


class TrackingUI(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node'), 'Node exercises the production card')
    def test_card(self):
        subprocess.run(['node', '--test', str(ROOT / 'tests/tracking_ui.cjs')], check=True, timeout=60)
