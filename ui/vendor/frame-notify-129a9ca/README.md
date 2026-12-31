# Frame Notify's iPhone Bluetooth helper

Unmodified `scripts/ancs_bridge.py`, `scripts/ancs_service.py` and
`scripts/ancs_protocol.py` from
[Frame Notify](https://github.com/Blackskydk/steam-frame-notify) at commit
`129a9ca4cbd592eb3606d2a9866e51c040cf55f3` (30 September 2026). MIT license,
see LICENSE.txt.

| File | SHA-256 |
| --- | --- |
| ancs_bridge.py | aad1f964175373459721a21d0e4b237cef0f3a7fdabb201ca42705598bc2ba86 |
| ancs_protocol.py | be4b1874113b6d6c93a7254ddb8393b10ed77702027812d1b1ad58c08e112b06 |
| ancs_service.py | d9b0f95bf5b41bdefd2c124d73199d53cdd3fd407b90f69b1006177c3ee50757 |

It pairs an iPhone over Bluetooth LE and reads its notifications through Apple's
Notification Center Service (ANCS). Its author reports it working with a physical
iPhone and Steam Frame.

`ui/frame_iphone.py` runs it on the Frame as `ancs_bridge.py --service`, with
`XDG_RUNTIME_DIR` and `XDG_STATE_HOME` set to Frame Control's own folders, so it
never touches an installed Frame Notify's files. Frame Notify's panel, history,
updater and service aren't included. Frame Control never asks it to clear
notifications on the iPhone.
