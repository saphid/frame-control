# Frame Notify's iPhone Bluetooth helper

Frame Control adapts `scripts/ancs_bridge.py`, `scripts/ancs_service.py` and
`scripts/ancs_protocol.py` from
[Frame Notify](https://github.com/Blackskydk/steam-frame-notify) at commit
`129a9ca4cbd592eb3606d2a9866e51c040cf55f3` (30 September 2026). MIT license,
see LICENSE.txt.

| File | Frame Control SHA-256 | Upstream SHA-256 |
| --- | --- | --- |
| ancs_bridge.py | c644857bdb8c8227ee5a44b8171bff636471ae1fc85254a8e36bee1c797fe9ee | aad1f964175373459721a21d0e4b237cef0f3a7fdabb201ca42705598bc2ba86 |
| ancs_protocol.py | be4b1874113b6d6c93a7254ddb8393b10ed77702027812d1b1ad58c08e112b06 | be4b1874113b6d6c93a7254ddb8393b10ed77702027812d1b1ad58c08e112b06 |
| ancs_service.py | 4842bec89f946f0ec908061e2fd71e1fce4037e71113817361e839fe66d05cde | d9b0f95bf5b41bdefd2c124d73199d53cdd3fd407b90f69b1006177c3ee50757 |

The local bridge tracks which device the user approved and tags notifications
with their connection session. It ignores superseded connection, subscription
and attribute write replies. Cancelling pairing stops the link check, and
only the active pairing session can complete setup. A disconnect signal retires
the old session even if the same Bluetooth paths are already connected again.
Each advertisement has its own D-Bus path. If registration succeeds after
cancellation, the helper unregisters only that advertisement. Only the
current pairing session can update the pairing screen. A delayed registration
reply preserves any prompt, accepted request or link check already in progress.
The bridge reads current device properties when registration finishes so a
stale startup snapshot cannot interrupt a live notification.
Accepting the code starts the five-minute deadline if advertising has yet
to start. A late advertising refusal still allows the approved phone to
finish pairing and verification. If subscriptions have already succeeded, the bridge
keeps listening and retries advertising when that session ends.

Before saving a phone, the helper verifies its Bluetooth address and bond
on the approved device path in the same BlueZ snapshot as the link check.
If a direct property read fails, the bridge can use a fresh snapshot of
the same bond. An unverified pairing stays paused across restarts.

The local service uses version 5 of the worker protocol. Pair, Retry and
Turn on Bluetooth each carry a one-use ID for the state that offered the
action and the phone address when present. Polling preserves these IDs.
Returning to the same state issues new ones. The service watches the
selected adapter and checks its power on a BlueZ NotReady error. Only
an explicit request can turn Bluetooth on.

Each pairing attempt has a separate ID. The `cancel_attempt` command
requires that ID, and older helpers cannot mistake it for a bare cancellation.
Each list of paired phones also has a fresh ID, including after a removal
within the same attempt. Both `remove_listed` and `pair_unlisted` require
the displayed attempt and list IDs. Removal also requires a displayed
address. Older components do not recognize these new commands.
If BlueZ fails to list or remove paired phones during setup, the service
discards the attempt and its choices. Pair again requests a fresh list
without restarting the helper or clearing the pairing marker.
The service checks the prompt ID and code, requires the displayed address for
Forget and reports each removal attempt. When writable, markers outside
the phone directory prevent reconnection during removal or replacement.
An empty pairing marker means setup was interrupted after confirmation.
The helper records verification and storage failures separately. Only a
successful save clears the pairing marker and allows forwarding to resume.
The service refuses a new pairing if it cannot save the replacement marker.
The service publishes the listening session while pairing instructions are
still visible. The ANCS protocol module and the MIT license are unchanged.

It pairs an iPhone over Bluetooth LE and reads its notifications through Apple's
Notification Center Service (ANCS). The upstream author reports testing the
original code with a physical iPhone and Steam Frame. Frame Control has tested
the local changes with simulated devices only.

`ui/frame_iphone.py` runs it on the Frame as `ancs_bridge.py --service`, with
`XDG_RUNTIME_DIR` and `XDG_STATE_HOME` set to Frame Control's own folders, so it
never touches an installed Frame Notify's files. Frame Notify's panel, history,
updater and service aren't included. Frame Control never asks it to clear
notifications on the iPhone.
