#!/bin/bash
# Frame-side: run one Android app in its own persistent Lepton instance.
# Copied into ~/Applications/Android/<package>/launch.sh by the Mac-side
# installer, next to app.apk, instance.id and (for 2D apps) the empty
# lepton-show-flatscreen marker. A non-Steam shortcut points at this file.
#
# Why not Lepton Development: it wipes every app it installed when it exits.
# A "steamlaunch" context (SteamAppId set) keeps app data in
# compatdata/<id>/internal across restarts and APK updates. Pattern from
# frame/t3code/launch.sh; see docs/apks.md.
set -euo pipefail

# Steam's reaper can start shortcuts without an exported PATH. Podman needs
# to find pasta in the child environment too.
export PATH="${PATH:-/bin}:/usr/local/bin:/usr/bin:/bin"

# The installer runs the same read-only check over SSH before copying an APK.
# Never infer an SDK from the tool name or run a path supplied by app metadata.
runtime() {
  python3 - "$@" <<'PY'
import json, os, re, sys
from pathlib import Path

steam = Path.home() / '.local/share/Steam/steamapps'

def inspect(release, sdk, appid):
    # missing and unavailable are certain. unknown: it's there, but not all of it can be read.
    tool = {'name': f'Lepton {release}', 'appid': appid, 'api': sdk, 'state': 'unknown', 'startable': False}
    try:
        manifest = (steam / f'appmanifest_{appid}.acf').read_text(errors='replace')
    except FileNotFoundError:
        manifest = None
    except OSError:
        manifest = ''
    fields = dict(re.findall(r'^\s*"(installdir|StateFlags)"\s+"([^"]+)"', manifest or '', re.M))
    folder = 'Lepton' if sdk == 30 else fields.get('installdir')
    try:
        if folder:
            root = steam / 'common' / folder
            tool.update(folder=folder, startable=(root / 'lepton').is_file() and os.access(root / 'lepton', os.X_OK))
        if manifest is None and not tool['startable']:
            return dict(tool, state='missing')
        # 4 is Steam's "fully installed". It stays set while an update downloads or waits.
        flags = fields.get('StateFlags', '')
        if (re.fullmatch('[0-9]+', flags) and not int(flags) & 4) or (folder and not tool['startable']):
            return dict(tool, state='unavailable')
        if not folder:
            return tool
        props = dict(line.split('=', 1) for line in (root / 'images/rootfs/system/build.prop')
                     .read_text(errors='replace').splitlines() if '=' in line)
    except OSError:
        return tool
    if (props.get('ro.build.version.sdk', str(sdk)) != str(sdk)
            or props.get('ro.build.version.release', str(release)) != str(release)
            or 'arm64-v8a' not in props.get('ro.product.cpu.abilist', 'arm64-v8a').split(',')):
        return dict(tool, state='unavailable')
    if 'ro.build.version.sdk' not in props:
        return tool
    return dict(tool, state='ready', build=props.get('ro.build.id', ''))

lepton11, lepton14 = inspect(11, 30, 3029110), inspect(14, 34, 5181730)
if sys.argv[1] == '--runtimes':
    print(json.dumps([lepton11, lepton14]))
elif lepton14['state'] in ('ready', 'unknown') and lepton14['startable']:
    print(steam / 'common' / lepton14['folder'] / 'lepton')
else:
    sys.exit("Lepton 14 isn't ready. Check its download in Steam.")
PY
}
if [[ "${1:-}" == --runtimes ]]; then
  runtime --runtimes
  exit
fi
DIR="$(cd "$(dirname "$0")" && pwd)"
# Lepton 11 needs only its program, as always: no check of its files may stop an app that starts without it.
api=30
LEPTON="$HOME/.local/share/Steam/steamapps/common/Lepton/lepton"
if grep -Eqs '"lepton_api": *34\b' "$DIR/meta.json"; then
  api=34
  LEPTON="$(runtime --lepton14)"
fi
[[ -x "$LEPTON" ]] || { echo "Lepton isn't installed. Check its download in Steam." >&2; exit 1; }
for need in "$DIR/app.apk" "$DIR/instance.id"; do
  [[ -f "$need" ]] || { echo "launch.sh: missing $need" >&2; exit 1; }
done

# A number that isn't a real Steam app; it names this app's Lepton context.
export SteamAppId="$(cat "$DIR/instance.id")"
[[ "$SteamAppId" =~ ^[0-9]+$ ]] || { echo "invalid instance.id" >&2; exit 1; }
# Keep the stable Lepton context, but identify the Android VR client as its
# actual Steam shortcut. Lepton applies LEPTON_ENV_* after its own passthrough.
if [[ -f "$DIR/shortcut.id" ]]; then
  shortcut="$(cat "$DIR/shortcut.id")"
  [[ "$shortcut" =~ ^[0-9]+$ ]] || { echo "invalid shortcut.id" >&2; exit 1; }
  export LEPTON_ENV_SteamAppId="$shortcut"
fi
exec 9>"$DIR/launch.lock"
flock -n 9 || { echo "Android app is already running" >&2; exit 1; }
CONTAINER="lepton-steamlaunch-$SteamAppId"
# Holding the lock means no launcher owns a running container: it was orphaned
# (this script SIGKILLed), so stop it rather than refuse every later Play. The
# name is this app's alone. A Lepton host process whose launcher was killed
# before it made the container may linger briefly; nothing else is killed.
if [[ "$(podman inspect --format '{{.State.Running}}' "$CONTAINER" 2>/dev/null || true)" == true ]]; then
  echo "Stopping orphaned $CONTAINER" >&2
  podman stop -t 5 "$CONTAINER" >/dev/null 2>&1 || true
fi
# Must be under ~/.local/share/Steam: only that tree is mounted in the container.
export STEAM_COMPAT_DATA_PATH="$HOME/.local/share/Steam/steamapps/compatdata/$SteamAppId"
export STEAM_COMPAT_SHADER_PATH="$HOME/.local/share/Steam/steamapps/shadercache/$SteamAppId"
export STEAM_FOSSILIZE_DUMP_PATH="$STEAM_COMPAT_SHADER_PATH/fozpipelinesv6/steamapp_pipeline_cache"
mkdir -p "$STEAM_COMPAT_DATA_PATH" "$STEAM_FOSSILIZE_DUMP_PATH"
# Preserve the OS identity if the user later removes the app with --keep-data.
pin="$STEAM_COMPAT_DATA_PATH/.frame-lepton14"
if [[ $api == 34 ]]; then
  if [[ ! -f "$pin" ]]; then
    [[ ! -e "$STEAM_COMPAT_DATA_PATH/internal" ]] || { echo "Existing Lepton 11 data" >&2; exit 1; }
    (set -C; : > "$pin")
  fi
elif [[ -e "$pin" ]]; then
  echo "Existing Lepton 14 data" >&2
  exit 1
fi

discard() {
  rm -f "$1/app.apk" "$1/lepton-show-flatscreen"
  rmdir "$1" || true
}
# A launcher that was killed (a power cut, say) left its frame-apk folder, and with it a whole old APK.
# Only a launcher of this app makes them, and this one holds the lock. A Lepton that outlived its launcher
# may still use one: until its container is up, a command line names the folder, or the container it's making.
# So look at the processes first, then at the container. If podman can't tell, the folders stay for a later start.
unused=()
for old in "$STEAM_COMPAT_DATA_PATH"/frame-apk.*; do
  [[ -d "$old" && ! -L "$old" ]] || continue
  # The names go in on stdin, so that grep doesn't find itself.
  grep -qsF -f - /proc/[0-9]*/cmdline <<<"${old##*/}"$'\n'"$CONTAINER" || unused+=("$old")
done
if [[ ${#unused[@]} -gt 0 ]] &&
    state="$(podman ps -a --filter "name=^$CONTAINER\$" --format '{{.State}}' 2>/dev/null)" &&
    [[ "$state" =~ ^(exited)?$ ]]; then
  for old in "${unused[@]}"; do
    discard "$old" || true
  done
fi

# Lepton's setpgid --foreground re-exec needs a terminal that Steam shortcuts
# and SSH don't have; give it its own session instead.
export IS_PARENT=true
# Keep this shell in Steam's process tree; setsid alone has no container cleanup.
stage=""
child=""
cleanup() {
  trap '' TERM INT HUP
  if [[ -n "$child" ]]; then
    kill -TERM -- "-$child" 2>/dev/null || true
    kill -TERM "$child" 2>/dev/null || true
  fi
  podman stop -t 5 "$CONTAINER" >/dev/null 2>&1 || true
  if [[ -n "$child" ]]; then
    kill -KILL -- "-$child" 2>/dev/null || true
    kill -KILL "$child" 2>/dev/null || true
    wait "$child" 2>/dev/null || true
  fi
  if [[ -n "$stage" ]]; then
    discard "$stage"
  fi
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT
trap 'exit 129' HUP
# Recent Lepton passes the host path straight to Android's package manager.
# Only Steam's tree is mounted there. Link the current inode on every launch
# so updates and rollbacks need no second persistent copy.
stage="$(mktemp -d "$STEAM_COMPAT_DATA_PATH/frame-apk.XXXXXXXX")"
ln "$DIR/app.apk" "$stage/app.apk" || cp "$DIR/app.apk" "$stage/app.apk"
if [[ -f "$DIR/lepton-show-flatscreen" ]]; then
  touch "$stage/lepton-show-flatscreen"
fi
export STEAM_COMPAT_INSTALL_PATH="$stage"
# 9>&-: the lock is this launcher's alone; Lepton's tree mustn't keep it held.
setsid --wait "$LEPTON" waitforexitandrun -- "$stage/app.apk" 9>&- &
child=$!
rc=0
wait "$child" || rc=$?
child=""
exit "$rc"
