#!/bin/sh
# Runs the tests, or any other command, on a network of its own that has only this computer (Linux). Nothing it starts
# can reach a headset, your home network or the internet, and whatever it leaves running ends with it.
# Usage: scripts/test-offline.sh [COMMAND...]   Without a command: the whole Python suite.
set -eu
[ $# -gt 0 ] || { cd "$(dirname "$0")/.."; set -- python3 -m unittest discover -s tests; }
unshare --user --map-current-user --net true 2>/dev/null || {
  echo "test-offline.sh: this system doesn't let you make a network of your own with unshare. Ubuntu 23.10 and newer" \
    "forbid it by default (kernel.apparmor_restrict_unprivileged_userns). See docs/testing.md." >&2; exit 1; }
# The shell stays as the first process: it clears away programs whose parent has gone, as tests expect.
exec unshare --user --map-current-user --keep-caps --net --pid --fork --kill-child --mount-proc \
  sh -c 'PATH=$PATH:/usr/sbin:/sbin ip link set lo up || exit; setpriv --inh-caps=-all --ambient-caps=-all -- "$@"; exit $?' sh "$@"
