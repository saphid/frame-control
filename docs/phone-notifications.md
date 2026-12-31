# Phone notifications in the headset

**Tools → Phone notifications** shows your phone's notifications and calls in
the headset while you play. Android and iPhone each have their own switch, and
both are off until you turn them on.

- [Android](#android) works over Wi-Fi with the KDE Connect app.
- [iPhone](#iphone) works over Bluetooth, with no app on the iPhone.

**Show** applies to both. Turning either on starts with **App name only**.
Frame Control applies a choice to include text only after the headset confirms
activation. If the reply is lost, check the setting again.

Before streaming, check that the card is on and choose **App name only**.
Wait for **Checking…** and **Saving…** to clear. Choose **Confirm app name only**
and wait for **App name only confirmed.** With a keyboard, Tab from **Show**
to the button and press Enter. Wait for any visible alert to finish.

Selecting the same menu item again does not save a new choice. The confirmation
button saves it again so the Frame can reject older full-text requests from
other updated windows. Frame Control then checks both cards against the saved
revision. If the checks disagree or fail, check the current choice and try
again before streaming. Confirmation describes the setting at the time of
the check. A later choice in another window can change it during a stream.

While the Frame saves **App name only**, the **Show** menu is unavailable.
To include text again, wait for the save to finish and make a new choice.
The menu also waits while you turn on a second phone type or run an action
such as **Try again**.
If you choose **App name only** while a full-text save is in progress, Frame
Control sends the restriction immediately to the selected headset. If you
switch headsets before the reply arrives, return to the original headset and
confirm its setting before sharing. The change never follows you to the other
headset.

**Using several versions?** Update Frame Control on every device, close older
copies and restart the Frame before relying on this protection. An older
client can overwrite the setting and an older worker can still show full text.

## Android

The phone runs the free **KDE Connect** app. It pairs with the KDE Connect that
Frame Control already copies to the Frame for the keyboard and trackpad (see
[streaming.md](streaming.md)), and a small Frame Control worker on the Frame
shows what the phone sends as a SteamVR notification. Nothing else is installed
on the phone or the Frame, and it needs no root.

## Set it up

1. In Frame Control, open **Tools → Phone notifications** and choose **Turn on**.
   The first time, Frame Control copies KDE Connect to the Frame if the keyboard
   and trackpad haven't already. The card then shows the name the Frame uses in
   KDE Connect.
2. On the phone, install **KDE Connect** from Google Play or F-Droid.
3. Put the phone on the same Wi-Fi as the Frame, or connect the Frame to the
   phone's hotspot. KDE Connect uses UDP and TCP port **1716**; networks that
   keep devices apart (guest or "client isolation" Wi-Fi) block it.
4. In the phone's KDE Connect app, find the Frame's name and tap
   **Request pairing**. If it isn't listed, use **Add devices by IP** in the
   app's menu and type the Frame's IP address.
5. Within about 30 seconds the request appears in the card (and as a message in
   the headset) with a key. Check the key matches the one the phone shows, then
   choose **Approve**. Frame Control verifies the displayed key again before
   accepting. If it changed, compare the new request. Choose **Reject** if
   you did not ask or the key doesn’t match.
6. When the phone's KDE Connect app asks, let it read notifications. Calls need
   its phone permission too.
7. **Send a test notification** checks that SteamVR shows messages.

### If the card says KDE Connect for Android is open on the Frame

You need KDE Connect on the phone, not on the Frame. Frame Control runs its own
copy on the Frame, in the background and without a window.

If you also installed KDE Connect for Android on the Frame (for example from
**Browse apps**), that app takes port 1716 while it's open. Frame Control's copy
then can't start, and the card used to say "Waiting for KDE Connect on the
Frame" for good. The Android app can't show notifications in SteamVR either.

1. Choose **Close KDE Connect for Android** in the card. The app stays installed.
   If several Android instances are running, Frame Control leaves them alone.
   Close KDE Connect in its window on the Frame.
2. Within about 5 seconds the card shows the name the Frame uses.
3. In KDE Connect on the phone, pair with that name. A pairing with the Android
   app on the Frame doesn't count.

Keep the app closed, or uninstall it from the Frame.

## iPhone

The iPhone shares its notifications with the Frame over Bluetooth, as it does
with a car or a watch. Frame Control uses the Bluetooth code of
[Frame Notify](https://github.com/Blackskydk/steam-frame-notify), which its
author reports working with a physical iPhone and Frame. **We haven't tested it with a
real iPhone ourselves yet.**

1. In **Tools → Phone notifications**, under **iPhone**, choose **Turn on**, then
   **Pair an iPhone**.
2. If the card lists phones the Frame already has and one is this iPhone, remove
   it there. On the iPhone, choose **Forget This Device** for the Frame. An older
   pairing usually can't carry notifications. Removing it also ends Bluetooth
   calls and audio from that phone.
3. On the iPhone, open **Settings → Bluetooth** and tap **Frame** under
   **Other Devices**. You have five minutes.
4. Compare the six-digit code in the card (also shown in the headset) with the
   one on the iPhone. If they match, choose **Yes, it matches** and accept on the
   iPhone too.
5. On the iPhone, tap **ⓘ** next to **Frame** and turn on **Share System
   Notifications**. The iPhone never asks for this, and nothing arrives without
   it. If the switch isn't there, turn the iPhone's Bluetooth off and on.

Good to know:

- The Frame and the iPhone need to be in Bluetooth range. Wi-Fi doesn't matter.
- If Bluetooth turns off, choose **Turn on Bluetooth** or turn it back on
  in the Frame's settings. Frame Control resumes looking for the saved phone
  when Bluetooth returns.
- Only notifications that arrive while connected show, each one once.
- Notifications the iPhone delivers quietly, for example during a Focus, show too.
- A call shows as a notification from Phone. You can't answer it from there.
- After the headset restarts, open **Tools → Phone notifications** once.
- **Forget this iPhone** stops forwarding and asks the Frame to remove the
  pairing. If removal fails, try again or remove the phone in the Frame's
  Bluetooth settings and choose **Forget this iPhone** again. After removal,
  choose **Forget This Device** on the iPhone.
- If the Frame cannot save a new pairing, notifications pause. Check storage
  and pair again. A Bluetooth bond can remain even when setup fails.
- If pairing stops after you confirm the code, the previous phone stays
  paused, including after a restart. Choose **Pair again** to resume.
- **Cancel** applies only to the pairing attempt shown in that window.
  **Pair** and **Try again** expire when the iPhone status changes.
  **Remove** and **My iPhone isn’t listed** apply only to the list you saw.
  If pairing or the list changed, check the latest choices and try again.
  If these controls are unavailable with an older worker, update Frame
  Control and restart the Frame.
- If the card warns that a change could not be saved, **remove the previous
  iPhone in the Frame's Bluetooth settings immediately**. Check storage and
  turn notifications off. An old pairing can reconnect after a restart if the
  Frame could not save the change.
- If you installed Frame Notify itself, use one or the other. Frame Control won't
  turn this on while Frame Notify is running.

## What shows in the headset

This table is for Android. iPhone notifications use the same wording and take
turns the same way.

| From the phone | In the headset |
|---|---|
| A new or changed notification | `App: Title — text` (up to 200 characters), or `Notification from App` with **App name only** |
| An incoming call | `Incoming call: Sam` (the contact, else the number), or `Incoming call` with **App name only** |
| A missed call | `Missed call: Sam`, or `Missed call` |
| A new message in a chat that already has a notification | The new message, the same way |
| A phone asking to pair | `Phone pairing request from Pixel 8 (key 822d5c02). Approve it in Frame Control.` |

- Notifications the phone marks silent are skipped, including the ones it sends
  again each time it reconnects, so there's no burst when you come back in range.
- The same notification with the same content shows once.
- SteamVR shows one of these messages at a time, for about 10 seconds. That is
  the rate limit: calls and pairing requests take the next turn, and
  notifications that arrive while a message is up collapse into the newest
  one, which ends with `(+N more)`. The others count as skipped.
- Family & comfort reminders share the same slot. If a phone message is up,
  the reminder waits for it instead of being lost.
- Only paired phones count. Frame Control's own keyboard-and-trackpad
  connections, which KDE Connect also lists as phones, are never shown, offered
  for pairing or changed.

## What a paired Android phone can do on the Frame

KDE Connect normally gives a paired phone every feature, including moving the
Frame's pointer, reading the Frame's clipboard, sending files, browsing the
Frame's files and running commands. Frame Control switches those off for each
phone when you approve it, before KDE Connect loads them, and checks again every
time the worker starts. A phone keeps only:

- notifications and calls (`kdeconnect_notifications`, `kdeconnect_telephony`),
- **Find my phone** from the card (`kdeconnect_findmyphone`),
- ping, battery and signal strength (`kdeconnect_ping`, `kdeconnect_battery`,
  `kdeconnect_connectivity_report`).

**Unpair** in the card removes a phone; it works while the phone is connected,
because KDE Connect 24.02 on the Frame can hang unpairing a device that's away.
You can always remove the Frame from the phone's KDE Connect app instead.

## Privacy

- **App, title and text** shows what the phone's notification says, so it
  appears in anything that captures or streams the headset view (Capture & Live,
  OBS, screenshots, clips, a Twitch stream). Choose **App name only** while
  streaming or when others can see the view. Changing privacy drops queued
  messages. A message already visible may stay until its current turn ends.
- Notification content, phone numbers and contact names are shown, never stored
  or sent anywhere else: the worker keeps only how many it showed or skipped and
  the last error, in `~/.local/state/frame-control/phone/state.json` on the Frame.
- The shared setting is `~/.config/frame-control/phone.json` on the Frame.
  Current workers show at most the app name if the file is missing, unreadable
  or written by an older helper without a revision. The Android on/off choice
  survives migration from a valid older file.
  Each saved choice has a revision. A client requesting full text must send
  the current `privacyRevision` with its `options` command. Enabling starts
  a new revision. An older client can still select app-only or turn off
  notifications. For a setting without a revision, choose **Confirm app name
  only** in the updated client before selecting full text.
- The Frame keeps the iPhone's name and Bluetooth address in
  `~/.local/state/frame-control/iphone` until removal succeeds. A saved
  removal or replacement marker prevents reconnection. If both the record
  and marker cannot be written, Frame Control tries to turn off automatic
  startup in `~/.config/frame-control/iphone.json`. If that also fails, the
  worker blocks forwarding and tries to leave a temporary block for this
  login. Neither temporary measure survives a headset restart.
- The Bluetooth helper records a hash and timestamp in that state directory
  when it forwards a dated notification to the worker. This prevents repeats
  even if the alert never reaches the display. Adding an entry removes entries
  older than 90 days and keeps at most the newest 2,000. Without another
  addition, older entries can remain. The list contains no notification text.
- While phone notifications are on, KDE Connect keeps running on the Frame and
  can be found by devices on the same network, as it is while the keyboard and
  trackpad are in use. **Turn off** stops it (unless the keyboard and trackpad
  are still in use).

## Limits

- KDE Connect (24.02) shows call alerts only. To answer or decline in VR,
  enable the separate experimental [Bluetooth call controls](headset-app.md#phone-calls-experimental).
  Ringer muting is unavailable.
- KDE Connect on iPhone can't send notifications or calls. Use [iPhone](#iphone)
  instead.
- Windows Phone Link and Samsung DeX aren't involved. KDE Connect works alongside
  them.
- After the headset restarts, open this card in Frame Control once to start the
  worker again. Until then nothing is forwarded.
- You don't need to open a KDE Connect app on the Frame. If KDE Connect on the
  Frame stops, the worker starts it again within about 5 seconds (it counts
  this as `restarts` in its state file), and the phone reconnects by itself.
- Replies, notification actions and pictures aren't shown.

## Testing status

**iPhone and the Android app conflict (31 December 2026).** Neither has been
tried on a Frame or with a real phone by us.

- The adapted Bluetooth code ran against a simulated iPhone and Bluetooth
  service (`tests/bluez_sim.py`). A simulated display received the pairing code
  and two distinct alerts, one before **Done** and one after. The worker skipped
  an older alert and a duplicate. Forget removed the simulated pairing. On a
  real Frame we only checked that its Bluetooth offers what the code needs.
- Android app conflict: Lepton, the Frame's Android layer, forwards the ports its
  apps open (read from its own network script on a real Frame). Finding, reporting
  and closing the app was tested with a stand-in process and port.

**We haven't tested a real phone ourselves.** On 19 December 2026 a simulated Android
phone (a script speaking KDE Connect's protocol from the Frame itself) was
used with the real KDE Connect 24.02.2 daemon and SteamVR on a real Frame
(SteamOS 0.5.7). Frame Control's own `/api/phone` handler ran on a Linux PC.
Checked there:

- Off by default: a status check started nothing on the Frame.
- Turning it on started KDE Connect and the worker. The pairing request
  appeared in the card with the first 8 characters of the daemon's
  verification key, a prompt showed in the headset, and **Approve** paired it.
- After approval the phone kept only the six plugins listed above.
- A notification, an incoming call, **Find my phone**, **App name only**,
  **Unpair** and **Turn off** worked. A silent notification didn't show. A
  burst of 6 notifications showed as 2 messages, with 4 skipped.
- A Family & comfort reminder sent during a phone message showed once that
  message had gone.
- The keyboard and trackpad still paired, and KDE Connect stayed running after
  they disconnected while phone notifications were on.

"Showed" means SteamVR's `vrcmd` reported success. Nobody was wearing the
headset, so legibility wasn't checked. A real Android phone, real calls and
real network discovery are still untested. Details and the run log:
[evidence/phone-notifications-2026-12-19.md](evidence/phone-notifications-2026-12-19.md).

### New messages in the same chat (24 December 2026)

If phone notifications were already on when you updated Frame Control, restart
the headset, then open **Tools → Phone notifications** in the updated app. This
starts the new helper. Quickly turning notifications off and back on can leave
the old helper running.

A tester's real phone was paired and the test notification showed, but messages
didn't. Messaging apps put each new message into the notification the chat
already has, and KDE Connect 24.02 reports that change with a different signal
(`ready`, from the notification itself) than the one Frame Control waited for.
So only the first message in a chat could show, and none if the chat already had
a notification when the phone connected. Frame Control now follows that signal.
This was checked with a simulated phone and KDE Connect 24.02.1 for x86-64 in a
container, whose notification code is the same as the Frame's 24.02.2. It wasn't
checked on a Frame or with a real phone.

If messages still don't show while the card says **Connected**, look in the
phone's KDE Connect app, in the notification settings for the Frame:

- the messaging app must be selected;
- **Send notifications only if the screen is off** must be off. With it on,
  the phone doesn't send alerts the headset can show while the phone is in use.

The test notification only checks SteamVR. It doesn't involve the phone. You
don't need KDE Connect on your computer: the phone talks straight to the Frame.
A travel router works if it lets the phone and the Frame reach each other (no
"client isolation" or guest network).

### KDE Connect crashing with a real phone (21 December 2026)

The first tester with a real phone (a Samsung foldable) reported KDE Connect on
the Frame crashing after pairing, while the phone kept losing its connection.
A simulated phone that sends notifications with icons as the Android app does
reproduced a crash in KDE Connect 24.02.2 itself (a segmentation fault in its
notifications plugin). It happens when a notification's icon download fails
after the phone drops off Wi-Fi or clears that notification, and the phone then
sends a notification with the same icon. KDE fixed this after 24.02. Frame
Control works around it by keeping each failed icon's file in place, so KDE
Connect never looks for the failed download again. Approving a phone also made
KDE Connect ask the phone 22 to 39 times in a second to send every notification
again, once for each plugin switched off. Now it asks once. With the change, the
same flows ran on a real Frame without a crash. Details:
[evidence/phone-notifications-crash-2026-12-21.md](evidence/phone-notifications-crash-2026-12-21.md).

Automated tests (`tests/test_phone.py`, `tests/phone_ui.cjs`; for iPhone
`tests/test_iphone.py`, `tests/iphone_ui.cjs`) replay real
`dbus-monitor` output from the Frame against a fake KDE Connect D-Bus, a fake
`vrcmd` and a fake `dbus-monitor`, and check the card's escaping and polling.
