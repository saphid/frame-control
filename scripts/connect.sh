#!/usr/bin/env zsh
# Mac-side: find the Steam Frame, create keys, add a `Host frame` alias to
# ~/.ssh/config, get a key onto the headset, and optionally disable SSH password
# logins. It first pairs through Valve's SteamOS devkit service (port 32000:
# approve on the headset, no password), else copies the key with the password.
#
# Verified on a Frame 2026-09-25 (except --harden and devkit pairing). Idempotent.
#
# Usage:
#   scripts/connect.sh [HOST_OR_IP]          # set up key + alias
#   scripts/connect.sh [HOST_OR_IP] --harden # also disable password auth
#
# Env: FRAME_USER (default steamos), FRAME_ALIAS (default frame).
set -euo pipefail

user_from_env=${+FRAME_USER}
FRAME_USER=${FRAME_USER:-steamos}
FRAME_ALIAS=${FRAME_ALIAS:-frame}
KEY="$HOME/.ssh/id_ed25519_frame"
# The devkit service only accepts ssh-rsa keys, so pairing uses a second key.
DEVKIT_KEY="$HOME/.ssh/id_rsa_frame_devkit"
CONFIG="$HOME/.ssh/config"
BEGIN_MARK="# >>> steam-frame ($FRAME_ALIAS) >>>"
END_MARK="# <<< steam-frame ($FRAME_ALIAS) <<<"
DEVKIT_PORT=32000
DEVKIT_SERVICE=_steamos-devkit._tcp
MAGIC_PHRASE=900b919520e4cf601998a71eec318fec  # fixed token Valve's client appends
NAME_RE='^[A-Za-z0-9][A-Za-z0-9._-]*$'
HOST_RE='^[A-Za-z0-9][A-Za-z0-9.:%-]*$'

harden=0
host_arg=""
for arg in "$@"; do
  case "$arg" in
    --harden) harden=1 ;;
    -h|--help) sed -n '2,13p' "$0"; exit 0 ;;
    -*) print -u2 "Unknown option: $arg"; exit 2 ;;
    *) host_arg="$arg" ;;
  esac
done

for name in FRAME_ALIAS FRAME_USER; do
  [[ "${(P)name}" =~ $NAME_RE ]] || { print -u2 "$name must be a plain name, not '${(P)name}'"; exit 2; }
done

port_open() {
  # nc resolves through the system resolver (including mDNS for .local).
  nc -z -G 3 "$1" "$2" >/dev/null 2>&1
}

# sshd, or the devkit service, which turns sshd on once a pairing is approved.
reachable() {
  port_open "$1" 22 || port_open "$1" $DEVKIT_PORT
}

# What a command printed within $1 seconds; dns-sd never exits by itself.
run_for() {
  local secs=$1; shift
  "$@" 2>/dev/null &
  local pid=$!
  sleep "$secs"
  kill $pid 2>/dev/null || true
  wait $pid 2>/dev/null || true
}

# Hosts advertising the devkit service over mDNS (dns-sd -B, then -L each).
discover_devkit() {
  local name target
  run_for 3 dns-sd -B $DEVKIT_SERVICE local. \
    | sed -n "s/.* Add .*${DEVKIT_SERVICE//./\\.}\\.[[:space:]]*//p" | awk '!seen[$0]++' | head -n 4 \
    | while IFS= read -r name; do
        target=$(run_for 2 dns-sd -L "$name" $DEVKIT_SERVICE local. \
          | sed -n 's/.* can be reached at \([^ :]*\):[0-9].*/\1/p' | head -n 1)
        [[ -n "$target" ]] && print -r -- "${target%.}"
      done | awk '!seen[$0]++'
}

pick_host() {
  if [[ -n "$host_arg" && ! "$host_arg" =~ $HOST_RE ]]; then
    print -u2 "  - $host_arg: isn't a host name or IP address"
    return 1
  fi
  local candidates=()
  [[ -n "$host_arg" ]] && candidates+=("$host_arg")
  if [[ -z "$host_arg" ]]; then
    local saved=$(ssh -G "$FRAME_ALIAS" 2>/dev/null | awk '$1 == "hostname" {print $2; exit}')
    [[ -n "$saved" && "$saved" != "$FRAME_ALIAS" && "$saved" =~ $HOST_RE ]] && candidates+=("$saved")
    candidates+=("$FRAME_ALIAS.local" "$FRAME_ALIAS")
  fi
  local h
  for h in "${candidates[@]}"; do
    if reachable "$h"; then
      print -r -- "$h"; return 0
    fi
    print -u2 "  - $h: not resolvable, or ports 22 and $DEVKIT_PORT closed"
  done
  [[ -n "$host_arg" ]] && return 1
  print -u2 "  - asking mDNS for $DEVKIT_SERVICE"
  for h in ${(f)"$(discover_devkit)"}; do
    if [[ "$h" =~ $HOST_RE ]] && reachable "$h"; then
      print -r -- "$h"; return 0
    fi
    print -u2 "  - $h: advertised, but not reachable"
  done
  return 1
}

# With Python, the setup is ui/frame_connect.py, as in the app. macOS's own python3 is a stub that opens an
# installer until the command line tools are there.
finder="${0:A:h}/../ui/frame_connect.py"
python_ready() {
  local py
  [[ -r "$finder" ]] && py=$(command -v python3) || return 1
  [[ "$OSTYPE" != darwin* || "$py" != /usr/bin/python3 ]] || xcode-select -p >/dev/null 2>&1 || return 1
  python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' 2>/dev/null
}

make_key() {  # path type comment [extra ssh-keygen args]
  if [[ ! -f "$1" ]]; then
    ssh-keygen -q -t "$2" "${@:4}" -N '' -C "$3" -f "$1"
    print "    created $1"
  else
    print "    exists: $1"
  fi
}

# Takes the lock Frame Control uses to edit ~/.ssh/config (ui/frame_devices.py), so a
# running app and this script never write over each other's change.
# Fails with 3 if the app has saved another connection since this started, which stays.
write_config() {
  local lockfd="" rc
  zmodload zsh/system 2>/dev/null
  touch "$CONFIG.frame-control.lock" 2>/dev/null
  zsystem flock -t 30 -f lockfd "$CONFIG.frame-control.lock" 2>/dev/null || lockfd=""
  if ! find_block >/dev/null; then rc=1
  elif [[ "$(managed_block)" == "$block_before" ]]; then write_config_locked; rc=$?
  elif [[ "$(configured HostName)" == "$HOST" && "$(configured User)" == "$FRAME_USER" && "${$(configured Port):-22}" == "$PORT" ]]; then rc=0
  else
    rc=3
    print -u2 "Frame Control saved another connection for '$FRAME_ALIAS' while this was running, so that one was kept: $(configured User) at $(configured HostName)."
    print -u2 "To use $HOST instead, run this again with it."
  fi
  [[ -n "$lockfd" ]] && zsystem flock -u "$lockfd"
  return $rc
}

# Where our block is, as "FIRST LAST", or nothing without one. Everything here goes by this, and by the same rule as
# find_block() in ui/frame_devices.py: one beginning and one end, in that order, and between them only what every
# version has written: "Host ALIAS" first, with its settings, then "Host *" with nothing after it. The user may have
# added plain settings and comments. Anything else could be somebody's: this fails then, and says so.
find_block() {
  local why=""
  if [[ -d "${CONFIG:h}" && ! -x "${CONFIG:h}" ]]; then why="Permission denied"
  elif [[ -L "$CONFIG" && ! -e "$CONFIG" ]]; then why="it's a link to a file that isn't there"
  elif [[ ! -e "$CONFIG" ]]; then return 0
  elif [[ ! -f "$CONFIG" ]]; then why="it isn't a file"
  elif [[ ! -r "$CONFIG" ]]; then why="Permission denied"; fi
  if [[ -n "$why" ]]; then
    print -u2 "$CONFIG can't be read, so nothing was changed in it ($why). Repair that, then run this again."
    return 1
  fi
  LC_ALL=C awk -v begin="$BEGIN_MARK" -v end="$END_MARK" -v host="Host $FRAME_ALIAS" '
    {sub(/\r$/, "")}
    $0 == begin {if (n++) bad = 1; first = NR; inside = 1; next}
    $0 == end {if (n++ != 1 || !inside) bad = 1; last = NR; inside = 0; next}
    !inside {next}
    /^[ \t]*$/ {next}
    !lines++ {if ($0 != host) bad = 1; next}
    star {bad = 1}
    $0 == "Host *" {star = 1; next}
    /^[ \t]*#/ {next}
    !/^[ \t]*[A-Za-z0-9]+[ \t=]/ || tolower($0) ~ /^[ \t]*(host|match)[ \t=]/ {bad = 1}
    END {
      if (!n) exit
      if (bad || n != 2 || !lines) exit 1
      print first, last
    }' "$CONFIG" && return 0
  print -u2 "It isn't clear where the managed block for '$FRAME_ALIAS' begins and ends in ~/.ssh/config, or something else is inside it. Nothing was changed in it. Repair it, then run this again."
  return 1
}

# Checks each step itself, since set -e is off here.
write_config_locked() {
  setopt localtraps
  local original="" new="" present=0 rc=0
  trap 'rm -f "$original" "$new"; print "\nStopped. The SSH alias wasn'\''t changed."; exit 130' INT
  trap 'rm -f "$original" "$new"; exit 129' HUP
  trap 'rm -f "$original" "$new"; exit 143' TERM
  original=$(mktemp "$CONFIG.frame-control.XXXXXXXX") || return 1
  if [[ -e "$CONFIG" || -L "$CONFIG" ]]; then
    present=1
    if ! cat "$CONFIG" > "$original"; then
      print -u2 "!! Writing $CONFIG failed. It's as it was."
      rc=1
    fi
  fi
  if (( rc == 0 )); then
    write_snapshot "$CONFIG" "$original" "$present" || rc=$?
  fi
  rm -f "$original" "$new"
  return $rc
}

# find_block and managed_block read the same bytes we copy into the proposed config.
write_snapshot() {
  local live=$1 CONFIG=$2 present=$3 at why
  new=$(mktemp "$live.frame-control.XXXXXXXX") || return 1
  at=$(find_block) || return 1
  if [[ "$(managed_block)" != "$block_before" ]]; then
    print -u2 "The SSH config changed during setup. Run this again."
    return 3
  fi
  local first=${at% *} last=${at#* }
  local block="$BEGIN_MARK
Host $FRAME_ALIAS
  HostName ${HOST//\%/%%}
  Port $PORT
  User $FRAME_USER
  IdentityFile ~/.ssh/${KEY:t}
  IdentityFile ~/.ssh/${DEVKIT_KEY:t}
  IdentitiesOnly yes
  ServerAliveInterval 30
Host *
$END_MARK"
  # Put it in front of the user's part, which stays as it is: ssh uses the first value it sees
  # per option, so this block must precede any other "Host frame" or "Host *". The trailing
  # "Host *" returns the rest of the file to global scope.
  {
    print -r -- "$block" &&
      if [[ -n "$at" ]]; then
        { (( first == 1 )) || head -n $(( first - 1 )) "$CONFIG"; } && tail -n +$(( last + 1 )) "$CONFIG"
      elif [[ -e "$CONFIG" ]]; then cat "$CONFIG"
      fi
  } > "$new" && chmod 600 "$new" || { print -u2 "!! Writing $live failed. It's as it was."; return 1; }
  if ! why=$(ssh -F "$new" -G "$FRAME_ALIAS" 2>&1 >/dev/null); then
    print -u2 "!! ssh can't read $live with the new entry, so it's as it was: ${${why%%$'\n'*}##*$new(:|) line <->: }"
    return 1
  fi
  if { (( present )) && ! cmp -s "$CONFIG" "$live"; } || { (( ! present )) && [[ -e "$live" || -L "$live" ]]; }; then
    print -u2 "The SSH config changed during setup. Run this again."
    return 3
  fi
  mv -f "$new" "$live" || { print -u2 "!! Writing $live failed. It's as it was."; return 1; }
}

# ssh's options for whom it may log in to, by its own rules: trust a first-seen host key (as ssh-copy-id's prompt
# would); a changed one still fails. Setup never uses a shared connection. Nor does ssh take old
# keys out of known_hosts then.
login_options=(-o ControlPath=none -o UpdateHostKeys=no -o StrictHostKeyChecking=accept-new)

# The port for $HOST: the one that the alias has, if it leads there. Otherwise 22, or for a name or address that was
# typed, the one that ssh itself takes for it.
usual_port() {
  local port=$(ssh -G "$FRAME_ALIAS" 2>/dev/null | awk -v at="${HOST:l}" '$1 == "hostname" {host = tolower($2)} $1 == "port" {port = $2} END {if (host == at) print port}')
  if [[ -n "$host_arg" ]]; then
    [[ -n "$port" ]] || port=$(ssh -G "$HOST" 2>/dev/null | awk '$1 == "port" {print $2; exit}') || true
  elif [[ "${HOST:l}" == "${FRAME_ALIAS:l}" && "$port" == "$(ssh -G no-entry-by-this-name 2>/dev/null | awk '$1 == "port" {print $2; exit}')" &&
      -z "$(ssh -v -G "$FRAME_ALIAS" 2>&1 | grep 'Applying options for [^ ]*[A-Za-z0-9_]')" ]]; then
    port=22  # no entry is about the alias, so that port is every host's
  fi
  if [[ "$port" =~ '^[0-9]+$' ]]; then print $port; else print 22; fi
}

# ssh refuses a config that others can write to. Take away that right, and change nothing else.
let_ssh_read() {
  [[ -z "$(find -L "$CONFIG" \( -perm -020 -o -perm -002 \) 2>/dev/null)" ]] || chmod go-w "$CONFIG" || true
}

# Which lines of known_hosts the user has to change for an address, the last one first so that the numbers stay
# right. Not `ssh-keygen -R`: it replaces the user's backup and a link, and removes lines that are for others too.
how_to_remove() {
  print -r -- "in ~/.ssh/known_hosts, $(ssh-keygen -F "$1" 2>/dev/null | awk -v name="$1" -v q="'" '
    /^# Host / {for (i = 1; i < NF; i++) if ($i == "line") line = $(i + 1); next}
    /^[#@]/ || !NF {next}
    {others = "line " line ", which is for other names too"
     if (/^[|]/ || tolower($1) == name) step = "delete line " line
     else if (index("," tolower($1) ",", "," name ",")) step = "take " q name q " out of " others
     else step = "change " others ", so that it no longer matches " q name q
     steps = steps ? step ", then " steps : step}
    END {print steps}')"
}

# Whether `ssh ALIAS` would log in with $HOST in our block. The block isn't there yet: it's only
# written for an address where a login has worked, since the app reads it as a headset that was set
# up, and saves its key. An earlier one still is, so everything it can set is given here.
key_login_works() {
  ssh -o BatchMode=yes -o ConnectTimeout=5 -o HostName="${HOST//\%/%%}" -o User="$FRAME_USER" -o Port="$PORT" -o IdentitiesOnly=yes \
    -i "$KEY" -i "$DEVKIT_KEY" "${login_options[@]}" "$FRAME_ALIAS" true 2>/dev/null
}

# Our managed block as it is now.
managed_block() {
  local at=$(find_block 2>/dev/null)
  [[ -z "$at" ]] || sed -n "${at% *},${at#* }p" "$CONFIG"
}
configured() {
  managed_block | LC_ALL=C awk -v key="$1" 'tolower($1)==tolower(key) {sub(/\r$/, "", $2); gsub(/%%/, "%", $2); print $2; exit}'
}

devkit_url() {
  if [[ "$HOST" == *:* ]]; then print -r -- "http://[$HOST]:$DEVKIT_PORT$1"
  else print -r -- "http://$HOST:$DEVKIT_PORT$1"; fi
}

# Valve's steamos-devkit-service: GET /properties.json names the login user; POST
# /register with "ssh-rsa <key> <comment> <magic>" shows an approve prompt in the
# headset (the comment is what it displays, 30 s to answer), then installs the key
# and turns sshd on. Returns non-zero with the reason in $devkit_why to fall back.
devkit_why=""
pair_with_devkit() {
  local props login comment body resp code text err
  print "==> Pairing through the headset's SteamOS devkit service (no password)"
  if [[ ! -r "$DEVKIT_KEY.pub" ]]; then
    devkit_why="can't read the pairing key $DEVKIT_KEY.pub"; return 1
  fi
  if ! props=$(curl -fsS --noproxy '*' -m 5 "$(devkit_url /properties.json)" 2>&1); then
    devkit_why="devkit service not reachable on port $DEVKIT_PORT: ${${props##*curl: }%%$'\n'*}"; return 1
  fi
  # properties.json is Valve's json.dumps(indent=2): "login" sits on its own line.
  login=$(print -r -- "$props" | sed -n 's/.*"login"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1)
  [[ "$login" =~ $NAME_RE && "$login" != root ]] || login=""
  # Before the prompt, so the password fallback uses this user too.
  if [[ -n "$login" && "$login" != "$FRAME_USER" ]]; then
    if (( user_from_env )); then
      print "    the headset logs in as '$login'; keeping FRAME_USER=$FRAME_USER"
    else
      FRAME_USER=$login
      print "    the headset logs in as '$FRAME_USER'"
    fi
  fi
  # One word: the headset splits the body on spaces and shows the third field.
  comment="frame-control@$(hostname -s | tr -cs 'A-Za-z0-9._-' '-' | sed 's/^[-.]*//; s/[-.]*$//')"
  [[ "$comment" == "frame-control@" ]] && comment="frame-control@computer"
  body="ssh-rsa $(awk '{print $2}' "$DEVKIT_KEY.pub") $comment $MAGIC_PHRASE"
  print "    In the headset: Steam Settings > Developer > Pair new host, then approve the request"
  # The headset refuses at once unless Steam is on its "Pair new host" screen
  # (verified on a Frame, 2026-09-26), so keep asking for 2 minutes while it's opened.
  local deadline=$(( SECONDS + 120 ))
  while true; do
    if ! resp=$(print -r -- "$body" | curl -sS --noproxy '*' -m 60 -H 'Content-Type: text/plain' \
        --data-binary @- -w '\n%{http_code}' "$(devkit_url /register)" 2>&1); then
      devkit_why="devkit pairing failed: no answer (${${resp##*curl: }%%$'\n'*})"; return 1
    fi
    code=${resp##*$'\n'}
    text=${resp%$'\n'*}
    [[ "$code" == 2* ]] && break
    err=$(print -r -- "$text" | sed -n 's/.*"error"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n 1)
    devkit_why="devkit pairing failed: ${err:-${text:-HTTP $code}}"
    [[ "$devkit_why" == *"pairing mode"* ]] && (( SECONDS < deadline )) || return 1
    sleep 3
  done
  # The approval is what turns sshd on, so it may take a moment to answer.
  local i
  for i in {1..10}; do
    key_login_works && return 0
    sleep 1
  done
  devkit_why="paired, but key login still fails"; return 1
}

if python_ready; then
  python3 "$finder" --alias "$FRAME_ALIAS" ${host_arg:+"$host_arg"} || exit $?
else
  print "==> Looking for the Steam Frame"
  find_block >/dev/null || exit 1  # before the password is used for nothing
  let_ssh_read
  block_before=$(managed_block)
  while ! HOST=$(pick_host); do
    print -u2 "Could not reach the Frame on port 22 or $DEVKIT_PORT."
    print -u2 "SteamOS 0.5.6 stopped publishing .local names; use its IP from Quick Settings."
    print -u2 "Check: Developer Mode on + user password set; same Wi-Fi; no client isolation."
    printf "Type the Frame's IP address (Quick Settings shows it), or press Enter to quit: " >&2
    typed=""
    if ! IFS= read -r typed; then
      exit 1
    fi
    typed=$(printf '%s' "$typed" | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
    [[ -n "$typed" ]] || exit 1
    host_arg="$typed"
  done
  PORT=$(usual_port) at=$HOST known=${HOST:l}  # how to show the address, and how known_hosts has it
  [[ "$PORT" == 22 ]] || at="$HOST port $PORT" known="[${HOST:l}]:$PORT"
  print "    found: $at"

  print "==> SSH keys"
  mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
  make_key "$KEY" ed25519 "mac->steam-frame"
  make_key "$DEVKIT_KEY" rsa "frame-control@$(hostname -s | tr -cs 'A-Za-z0-9._-' '-' | sed 's/^[-.]*//; s/[-.]*$//')" -b 3072

  if (( ! user_from_env )); then
    prev_user=$(configured User)
    if [[ "$prev_user" =~ $NAME_RE ]]; then FRAME_USER=$prev_user; fi
  fi

  print "==> Checking key login"
  trap 'print "\nStopped. The SSH alias wasn'\''t changed."; exit 130' INT  # at ssh's password prompt too
  if key_login_works; then
    print "    key login already works"
  elif pair_with_devkit; then
    print "    paired; key login OK"
  else
    print "    $devkit_why; falling back to the password"
    printf "Send the Developer Mode password to %s at %s? Only if that's your Frame [y/N]: " "$FRAME_USER" "$at"
    answer=""
    IFS= read -r answer || true
    answer=${answer:l}
    if [[ "$answer" != y && "$answer" != yes ]]; then
      print "\nNothing was sent. To use another address, run this again with it."
      exit 1
    fi
    print "    copying key (enter the Developer Mode password once)"
    # HostName: exactly this host, whatever ~/.ssh/config has for its name.
    ssh-copy-id -i "$KEY.pub" -o IdentitiesOnly=yes -o HostName="${HOST//\%/%%}" -o Port="$PORT" "${login_options[@]}" "$FRAME_USER@$HOST" || true
    if ! key_login_works; then
      print -u2 "Key login still failing after ssh-copy-id. Check the password and run this again."
      [[ -z "$(ssh-keygen -F "$known" 2>/dev/null | grep -v '^[#@]')" ]] ||
        print -u2 "If you reset or reinstalled the Frame, it has a new SSH key. Remove the old one: $(how_to_remove "$known"). Then run this again."
      exit 1
    fi
    print "    key login OK"
  fi
  print "==> ~/.ssh/config alias '$FRAME_ALIAS' -> $HOST"
  write_config || { [[ $? == 3 ]] || print -u2 "Could not write $CONFIG."; exit 1; }
  trap - INT
  (( harden )) || print "\nDone. Try: ssh $FRAME_ALIAS"
fi

if (( harden )); then
  print "==> Disabling SSH password auth (sudo password asked on the Frame)"
  # shellcheck disable=SC2016
  if ! ssh -t -o UpdateHostKeys=no "$FRAME_ALIAS" '
    set -e
    grep -Eiq "^[[:space:]]*Include[[:space:]]+/etc/ssh/sshd_config\.d/\*\.conf" /etc/ssh/sshd_config \
      || { echo "sshd_config has no sshd_config.d include; not hardening."; exit 1; }
    printf "PasswordAuthentication no\nKbdInteractiveAuthentication no\n" \
      | { sudo mkdir -p /etc/ssh/sshd_config.d; sudo tee /etc/ssh/sshd_config.d/01-frame-keys-only.conf >/dev/null; }
    sudo sshd -t
    sudo systemctl reload sshd
    echo "password auth disabled"
  '; then
    print -u2 "!! Hardening failed. If the drop-in was written, it will disable password SSH"
    print -u2 "!! on the next sshd restart. To undo it:"
    print -u2 "!!   ssh $FRAME_ALIAS 'sudo rm -f /etc/ssh/sshd_config.d/01-frame-keys-only.conf'"
    exit 1
  fi
  if ssh -o BatchMode=yes -o ConnectTimeout=5 -o UpdateHostKeys=no "$FRAME_ALIAS" true; then
    print "    key login still OK after hardening"
    print "\nDone. Try: ssh $FRAME_ALIAS"
  else
    print -u2 "!! Key login FAILED after hardening. Password SSH is now off."
    print -u2 "!! Recover via RDP or 'adb shell' (USB-C), then run:"
    print -u2 "!!   sudo rm /etc/ssh/sshd_config.d/01-frame-keys-only.conf && sudo systemctl reload sshd"
    exit 1
  fi
fi
