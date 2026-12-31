"""Fixture-only tests for headset metrics; no device access."""
import sandbox  # noqa: F401
import json
from pathlib import Path, PureWindowsPath
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_headset_metrics as metrics


class HeadsetMetrics(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ticks = self.patch(metrics.frame_status, 'cpu_ticks', return_value=None)
        self.patch(metrics, 'LOCK', new=self.root / 'smoke-lock')

    def patch(self, obj, name, **kwargs):
        patch = mock.patch.object(obj, name, **kwargs)
        result = patch.start()
        self.addCleanup(patch.stop)
        return result

    def fixture(self, files):
        # Windows disallows colons in directory names. Only translate at the
        # fixture boundary so the probe still sees Linux IIO paths and globs.
        def local_path(path):
            relative = str(path).replace('\\', '/').lstrip('/')
            return self.root / relative.replace('iio:device', 'iio-device')

        for path, content in files.items():
            node = local_path(path)
            node.parent.mkdir(parents=True, exist_ok=True)
            node.write_text(content)
        real_glob = metrics.glob.glob
        self.patch(metrics.glob, 'glob', side_effect=lambda pattern: [
            '/' + Path(p).relative_to(self.root).as_posix().replace('iio-device', 'iio:device')
            for p in real_glob(str(local_path(pattern)))])
        real_read = metrics._read
        self.patch(metrics, '_read', side_effect=lambda path: real_read(local_path(path)))

    def test_sensor_readings_and_zero_values(self):
        self.ticks.return_value = (500, 100)
        self.fixture({'/sys/class/devfreq/3d00000.gpu/cur_freq': '450000000',
                      '/sys/class/thermal/thermal_zone9/type': 'cpu3_top_thermal',
                      '/sys/class/thermal/thermal_zone9/temp': '45321',
                      '/sys/bus/iio/devices/iio:device8/in_temp_pcba_at_wifi_input': '37500',
                      '/sys/class/hwmon/hwmon3/name': 'frame_fan',
                      '/sys/class/hwmon/hwmon3/fan1_input': '0',
                      '/proc/meminfo': 'MemTotal: 8192 kB\nMemAvailable: 2048 kB\n'})
        self.patch(metrics.frame_status, 'battery', return_value={'percent': 0, 'status': 'Discharging'})
        result = metrics.snapshot()
        self.assertEqual(result['cpuTicks'], (500, 100))
        self.assertEqual(result['gpuMHz'], 450)
        self.assertEqual(result['battery'], {'percent': 0, 'status': 'Discharging'})
        self.assertEqual(result['temperatures'], [{'label': 'cpu3_top_thermal', 'celsius': 45.32},
                                                   {'label': 'pcba_at_wifi', 'celsius': 37.5}])
        self.assertEqual(result['fans'], [{'label': 'frame_fan', 'rpm': 0}])
        self.assertEqual(result['memory'], {'usedBytes': 6291456, 'totalBytes': 8388608})
        json.dumps(result, allow_nan=False)

    def test_windows_fan_parent_paths_preserve_label_and_driver_fallback(self):
        self.fixture({'/sys/class/hwmon/hwmon3/name': 'frame_fan',
                      '/sys/class/hwmon/hwmon3/fan1_input': '0',
                      '/sys/class/hwmon/hwmon3/fan2_input': '1200',
                      '/sys/class/hwmon/hwmon3/fan2_label': 'Auxiliary'})
        self.patch(metrics.frame_status, 'battery', return_value=None)
        # Exercise the backslash parent plus slash suffix even on Linux.
        with mock.patch.object(metrics, 'Path', PureWindowsPath):
            self.assertEqual(metrics.snapshot()['fans'], [{'label': 'frame_fan', 'rpm': 0},
                                                          {'label': 'Auxiliary', 'rpm': 1200}])

    def test_unavailable_and_invalid_readings(self):
        self.fixture({'/sys/class/thermal/thermal_zone1/temp': '999999999',
                      '/sys/class/hwmon/hwmon0/fan1_input': '-1',
                      '/proc/meminfo': 'MemTotal: 100 kB\nMemAvailable: 101 kB\n'})
        self.patch(metrics.frame_status, 'battery', return_value={'percent': float('nan'), 'status': 'Unknown'})
        result = metrics.snapshot()
        self.assertEqual(result['battery'], {'percent': None, 'status': None})
        self.assertIsNone(result['temperatures'][0]['celsius'])
        self.assertIsNone(result['fans'][0]['rpm'])
        self.assertIsNone(result['memory'])
        json.dumps(result, allow_nan=False)

    def test_empty_and_unreadable_sources(self):
        self.fixture({})
        self.patch(metrics.frame_status, 'battery', side_effect=PermissionError())
        self.assertEqual(metrics.snapshot(), {'cpuTicks': None, 'gpuMHz': None, 'battery': {'percent': None, 'status': None},
                                              'temperatures': [], 'fans': [], 'memory': None})

    def test_smoke_lock_prevents_sensor_access(self):
        metrics.LOCK.touch()
        battery = self.patch(metrics.frame_status, 'battery')
        with self.assertRaises(RuntimeError):
            metrics.snapshot()
        battery.assert_not_called()


if __name__ == '__main__':
    unittest.main()
