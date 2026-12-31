# Frame Notify's iPhone Bluetooth helper

Frame Control adapts `scripts/ancs_bridge.py`, `scripts/ancs_service.py` and
`scripts/ancs_protocol.py` from
[Frame Notify](https://github.com/Blackskydk/steam-frame-notify) at commit
`129a9ca4cbd592eb3606d2a9866e51c040cf55f3` (30 September 2026). MIT license,
see LICENSE.txt.

| File | Frame Control SHA-256 | Upstream SHA-256 |
| --- | --- | --- |
| ancs_bridge.py | bb5776632d6a2d10a8fe9bd826ae8c8f79ac9d48f96e2d617f46c9a45d6e79ee | aad1f964175373459721a21d0e4b237cef0f3a7fdabb201ca42705598bc2ba86 |
| ancs_protocol.py | be4b1874113b6d6c93a7254ddb8393b10ed77702027812d1b1ad58c08e112b06 | be4b1874113b6d6c93a7254ddb8393b10ed77702027812d1b1ad58c08e112b06 |
| ancs_service.py | 925cc8c4c42d49f6ccc3916b25a28ed84bda6a040d5f0755bae8333a0059eebc | d9b0f95bf5b41bdefd2c124d73199d53cdd3fd407b90f69b1006177c3ee50757 |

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
If BlueZ refuses advertising after subscriptions succeed, the bridge keeps
listening and retries advertising when that session ends.

Before saving a phone, the helper verifies its Bluetooth address and bond
on the approved device path in the same BlueZ snapshot as the link check.
If a direct property read fails, the bridge can use a fresh snapshot of
the same bond. An unverified pairing stays paused across restarts.

The local service uses version 4 of the worker protocol. Each pairing attempt
has a separate ID. The `cancel_attempt` command requires that ID, and older
helpers cannot mistake it for a bare cancellation.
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
The pairing marker records cancellation so the user can resume setup after
a restart without a misleading storage warning.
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
