"""ui/frame_vrshot.py's eye switch, against a stand-in for SteamVR's OpenVR library."""
import contextlib
import ctypes as C
import io
import json
import runpy
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import sandbox  # noqa: F401  (first: keeps tests off real data and services)

SCRIPT = Path(__file__).resolve().parent.parent / 'ui' / 'frame_vrshot.py'


class FakeVR:
    """Just the calls frame_vrshot.py makes; the headset view starts on the left eye."""

    def __init__(self, interface=True, obeys=True):
        self.mode, self.down = 0, False
        none = C.CFUNCTYPE(None)(lambda: None)
        self.keep = [none, none,
                     C.CFUNCTYPE(None, C.c_int)(lambda mode: setattr(self, 'mode', mode) if obeys else None),
                     C.CFUNCTYPE(C.c_int)(lambda: self.mode)]
        self.table = (C.c_void_p * 9)(*(C.cast(f, C.c_void_p).value for f in self.keep))

        def get_interface(name, err):
            self.asked = name
            if not interface:
                err._obj.value = 105
                return None
            return C.addressof(self.table)
        # Functions, as ctypes' are, so the script can set restype and argtypes.
        self.VR_InitInternal2 = lambda err, kind, startup: 1
        self.VR_GetGenericInterface = get_interface

        def shutdown():
            self.down = True
        self.VR_ShutdownInternal = shutdown


class MirrorEye(unittest.TestCase):
    def run_script(self, vr, eye):
        out = io.StringIO()
        clock = iter(range(1000))
        with mock.patch.object(C, 'CDLL', return_value=vr), mock.patch.object(sys, 'argv', ['-', eye]), \
                mock.patch.dict(sys.modules, {'time': SimpleNamespace(time=lambda: next(clock), sleep=lambda s: None)}), \
                contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as done:
            runpy.run_path(str(SCRIPT), run_name='__main__')
        self.assertTrue(vr.down, 'SteamVR keeps a client that never shuts down')
        return done.exception.code, json.loads(out.getvalue())

    def test_switches_to_the_right_eye_and_back(self):
        vr = FakeVR()
        self.assertEqual(self.run_script(vr, 'right'), (0, {'eye': 'right'}))
        self.assertEqual(vr.asked, b'FnTable:IVRHeadsetView_001')
        self.assertEqual(vr.mode, 1)  # HeadsetViewMode_Right
        self.assertEqual(self.run_script(vr, 'left'), (0, {'eye': 'left'}))
        self.assertEqual(vr.mode, 0)

    def test_says_so_when_steamvr_cannot_or_does_not_switch(self):
        code, result = self.run_script(FakeVR(interface=False), 'right')
        self.assertEqual((code, result), (3, {'error': "This SteamVR can't switch eyes (105)"}))
        code, result = self.run_script(FakeVR(obeys=False), 'right')
        self.assertEqual((code, result), (3, {'error': "SteamVR didn't switch to the right eye"}))


if __name__ == '__main__':
    unittest.main()
