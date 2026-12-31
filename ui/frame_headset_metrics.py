"""Read-only, on-demand Frame sensor readings for the headset dashboard."""
import glob
import math
from pathlib import Path

import frame_status

LOCK = Path('/tmp/frame-test.lock')
_LIMIT = 32


class MetricsPaused(RuntimeError):
    pass


def _read(path):
    try:
        with open(path, encoding='utf-8', errors='replace') as source:
            return source.read(4096).strip()
    except OSError:
        return None


def _number(path, scale, low, high):
    try:
        value = int(_read(path)) * scale
        return round(value, 2) if math.isfinite(value) and low <= value <= high else None
    except (TypeError, ValueError, OverflowError):
        return None


def _label(value, fallback):
    # Sensor names are kernel-provided; keep them short and display as text.
    return (value or fallback)[:80]


def _memory():
    fields = {}
    for line in (_read('/proc/meminfo') or '').splitlines():
        key, sep, value = line.partition(':')
        if sep and key in ('MemTotal', 'MemAvailable'):
            try:
                parts = value.split()
                if len(parts) == 2 and parts[1] == 'kB':
                    fields[key] = int(parts[0]) * 1024
            except ValueError:
                pass
    total, available = fields.get('MemTotal'), fields.get('MemAvailable')
    if total is None or available is None or total <= 0 or not 0 <= available <= total:
        return None
    return {'usedBytes': total - available, 'totalBytes': total}


def snapshot():
    """Return JSON-safe values; absent or invalid measurements are null/empty."""
    if LOCK.exists():
        raise MetricsPaused('Metrics are paused during a headset test.')
    try:
        raw_battery = frame_status.battery() or {}
    except (OSError, ValueError, OverflowError):
        raw_battery = {}
    percent = raw_battery.get('percent')
    if isinstance(percent, bool) or not isinstance(percent, (int, float)) or not 0 <= percent <= 100 or not math.isfinite(percent):
        percent = None
    state = raw_battery.get('status')
    if state not in ('Charging', 'Discharging', 'Not charging', 'Full'):
        state = None

    temperatures = []
    for node in sorted(glob.glob('/sys/class/thermal/thermal_zone*'))[:_LIMIT]:
        value = _number(node + '/temp', .001, -273.15, 200)
        temperatures.append({'label': _label(_read(node + '/type'), Path(node).name), 'celsius': value})
    for path in sorted(glob.glob('/sys/bus/iio/devices/iio:device*/in_temp_*_input'))[:_LIMIT]:
        temperatures.append({'label': _label(Path(path).stem.removeprefix('in_temp_').removesuffix('_input'), 'Board'),
                             'celsius': _number(path, .001, -273.15, 200)})
    fans = []
    for path in sorted(glob.glob('/sys/class/hwmon/hwmon*/fan*_input'))[:_LIMIT]:
        node = str(Path(path).parent)
        channel = Path(path).stem.removesuffix('_input')
        name = _read(node + '/' + channel + '_label') or _read(node + '/name')
        fans.append({'label': _label(name, channel), 'rpm': _number(path, 1, 0, 100000)})
    return {'cpuTicks': frame_status.cpu_ticks(),
            'gpuMHz': _number('/sys/class/devfreq/3d00000.gpu/cur_freq', 1e-6, 0, 10000),
            'battery': {'percent': percent, 'status': state}, 'temperatures': temperatures,
            'fans': fans, 'memory': _memory()}
