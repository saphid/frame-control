"""Check the app's basic status against SteamOS without returning personal data."""
from pathlib import Path

build = next((line.split('=', 1)[1].strip('"') for line in Path('/etc/os-release').read_text().splitlines()
              if line.startswith('BUILD_ID=')), None)
sample = api['status'](basic=True, system_only=True)
if not build or sample['os']['build'] != build:
    raise SystemExit(1)
percent = (sample['battery'] or {}).get('percent')
if not (type(percent) in (int, float) and 20 <= percent <= 100 and sample['memory']
        and sample['disk']['home'] and sample['services']['steamvr']):
    raise SystemExit(2)
print(f'SteamOS {build}, battery {percent}% ({sample["battery"]["status"]})')
