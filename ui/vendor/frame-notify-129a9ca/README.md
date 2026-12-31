# Frame Notify's iPhone Bluetooth helper

Frame Control adapts `scripts/ancs_bridge.py`, `scripts/ancs_service.py` and
`scripts/ancs_protocol.py` from
[Frame Notify](https://github.com/Blackskydk/steam-frame-notify) at commit
`129a9ca4cbd592eb3606d2a9866e51c040cf55f3` (30 September 2026). MIT license,
see LICENSE.txt.

| File | Frame Control SHA-256 | Upstream SHA-256 |
| --- | --- | --- |
| ancs_bridge.py | 8328ae8466da04122cbe888175a6afaaf38d305ed6eba3f63465a56e249c3adb | aad1f964175373459721a21d0e4b237cef0f3a7fdabb201ca42705598bc2ba86 |
| ancs_protocol.py | be4b1874113b6d6c93a7254ddb8393b10ed77702027812d1b1ad58c08e112b06 | be4b1874113b6d6c93a7254ddb8393b10ed77702027812d1b1ad58c08e112b06 |
| ancs_service.py | a564a8ed38cfd55bf16b2f9e9c897240cde0734837ad4126d355e889182a355d | d9b0f95bf5b41bdefd2c124d73199d53cdd3fd407b90f69b1006177c3ee50757 |

The local bridge tracks which device the user approved and tags notifications
with their connection session. It ignores superseded connection, subscription
and attribute write replies. Cancelling pairing stops the link check, and
only the active pairing session can complete setup.
The local service uses version 2 of the worker
protocol. It checks the prompt ID and code, requires the displayed address for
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
