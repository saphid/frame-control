"""Read-only part of the isolated preflight. No account or game names leave the Frame."""
import contextlib
import io
import json
import subprocess


def idle_games(page):
    # Steam can list games without a reaper. Only SteamVR and its beta are exempt.
    with page() as client:
        ids = client.eval('globalThis.SteamUIStore?.RunningApps?.map(a => a.appid) ?? null')
    if not isinstance(ids, list) or any(str(app) not in ('250820', '1009850') for app in ids):
        return False
    # Include unregistered Lepton sessions too. A failed inventory is not an empty one.
    names = subprocess.run(['podman', 'ps', '--format', '{{.Names}}'], check=True,
                           stdout=subprocess.PIPE, timeout=5).stdout.split()
    return not any(name.startswith(b'lepton-steamlaunch-') for name in names)


def sample(sensors, battery, page):
    with contextlib.redirect_stdout(io.StringIO()) as output:
        exec(sensors, {})
    state = json.loads(output.getvalue())
    # The smoke sample includes controller batteries. Require the app's system gauge.
    percent = (battery(system_only=True) or {}).get('percent')
    state['battery'] = [percent]
    state['idle'] = (state['activity'] == 3 and type(percent) in (int, float)
                     and 20 <= percent <= 100 and idle_games(page))
    return state
