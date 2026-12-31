#!/bin/sh
# Run from a trusted checkout on the Linux computer paired with the Frame.
set -eu
cd "$(dirname "$0")/.."
root="$HOME/.local/share/frame-queue"
worker="$root/worker"
operators="$root/automation/frame_checks"
units="$HOME/.config/systemd/user"
state="$HOME/.local/state/frame-queue"
umask 077
mkdir -p "$units" "$HOME/.local/bin" "$state" "$operators"
exec 8>>"$state/timer.lock"
flock -x 8
exec 9>>"$state/worker.lock"
flock -n 9 || { echo 'Worker or installer busy. Retry when idle.' >&2; exit 1; }

stage=$(mktemp -d "$root/worker.stage.XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
trap 'exit 1' HUP INT TERM

# A pre-upgrade process can be waiting on SQLite before it takes worker.lock.
# Identify the files it loaded by inode. New workers ignore these old paths
# and use only the current managed copy or genuine operator files.
legacy="$stage/legacy-checks"
if [ -d "$worker/legacy-checks" ]; then
  cp -al "$worker/legacy-checks" "$legacy"
elif [ -d "$worker/migration-pending" ]; then
  cp -al "$worker/migration-pending" "$legacy"
elif [ ! -d "$worker" ] && [ -f "$root/automation/frame_queue.py" ]; then
  mkdir "$legacy"
  if [ -f "$root/managed-checks" ]; then
    cp "$root/managed-checks" "$stage/old-names"
  else
    # The first version shipped just status.py.
    echo status.py > "$stage/old-names"
  fi
  while IFS= read -r name; do
    case "$name" in */*|.*|'') exit 1 ;; esac
    if [ -f "$operators/$name" ] && [ ! -L "$operators/$name" ]; then
      ln "$operators/$name" "$legacy/$name"
    fi
  done < "$stage/old-names"
  rm "$stage/old-names"
fi

validate() {
  for check in automation/frame_checks/*.py; do
    [ -f "$check" ] || continue
    name=${check##*/}
    if [ -e "$operators/$name" ] || [ -L "$operators/$name" ]; then
      if [ ! -L "$operators/$name" ] && [ "$operators/$name" -ef "$legacy/$name" ]; then continue; fi
      echo "Refusing to replace operator check $name" >&2
      exit 1
    fi
  done
}
validate
mkdir -p "$stage/automation/frame_checks" "$stage/tests/smoke" "$stage/ui"
install -m 700 automation/frame_queue.py "$stage/automation/"
install -m 600 automation/frame_probe.py automation/frame_idle.py "$stage/automation/"
install -m 600 tests/smoke/frame_smoke.py "$stage/tests/smoke/"
install -m 600 ui/frame_status.py ui/frame_steam.py "$stage/ui/"
for check in automation/frame_checks/*.py; do
  [ -f "$check" ] || continue
  install -m 600 "$check" "$stage/automation/frame_checks/"
done
ln -s ../automation/frame_checks "$stage/operator-checks"

# Recheck after staging. The worker also rejects ambiguous names on every read.
validate

# Publish all managed files together. The operator directory is never copied.
python3 -I - "$stage" "$worker" <<'PY'
import ctypes
import os
import sys

stage, dest = map(os.fsencode, sys.argv[1:])
if not os.path.exists(dest):
    os.rename(stage, dest)
elif ctypes.CDLL(None, use_errno=True).renameat2(-100, stage, -100, dest, 2):  # AT_FDCWD, RENAME_EXCHANGE
    error = ctypes.get_errno()
    raise OSError(error, os.strerror(error))
PY

# Keep the original service entry point and any local systemd overrides.
ln -sfn ../worker/automation/frame_queue.py "$root/automation/frame_queue.py"
ln -sfn "$root/automation/frame_queue.py" "$HOME/.local/bin/frame-queue"

# A delayed old tick may use the old path only for an unchanged check.
# Retire withdrawn or superseded code without moving operator replacements.
for file in "$worker/legacy-checks"/*.py; do
  [ -f "$file" ] || continue
  name=${file##*/}
  if [ ! -L "$operators/$name" ] && [ "$operators/$name" -ef "$file" ]; then
    if cmp -s "$file" "$worker/automation/frame_checks/$name" &&
       { [ "$name" != status.py ] || cmp -s "$root/ui/frame_status.py" "$worker/ui/frame_status.py"; }; then
      continue
    fi
    mkdir -p "$root/legacy"
    mv -T "$operators/$name" "$root/legacy/$name"
  fi
done

# Only a fresh installation can start the timer implicitly. An earlier
# activation attempt may have been followed by a deliberate manual pause.
pending="$state/activation-pending"
first=no
if [ ! -e "$units/frame-queue.timer" ] && [ ! -e "$pending" ]; then
  touch "$pending"
  first=yes
fi
install -m 600 automation/systemd/frame-queue.* "$units/"
systemctl --user daemon-reload
if [ "$first" = yes ] && [ ! -e "$state/review-hold" ] && [ ! -e "$state/paused" ]; then
  systemctl --user enable --now frame-queue.timer
  rm -f "$pending"
elif [ -e "$pending" ]; then
  echo 'Initial activation unconfirmed. Use frame-queue resume when ready.' >&2
fi
