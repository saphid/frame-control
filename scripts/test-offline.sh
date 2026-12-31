#!/bin/sh
# Runs the tests, or any other command, on a network of its own that has only this computer (Linux). Nothing it starts
# can reach a headset, your home network or the internet, and whatever it leaves running ends with it.
# Usage: scripts/test-offline.sh [COMMAND...]   Without a command: the whole Python suite.
set -eu
[ $# -gt 0 ] || { cd "$(dirname "$0")/.."; set -- python3 -m unittest discover -s tests; }
# The shell stays as the first process: it clears away programs whose parent has gone, as tests expect.
exec unshare --user --map-current-user --keep-caps --net --pid --fork --kill-child --mount-proc \
  sh -c 'PATH=$PATH:/usr/sbin:/sbin ip link set lo up || exit; setpriv --inh-caps=-all --ambient-caps=-all -- "$@"; exit $?' sh "$@"
