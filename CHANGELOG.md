# Changelog

## Unreleased

- **Copy to Downloads** waits if it can't reach the headset. It tries less
  often while the headset is away and resumes when it reconnects. For a
  saved headset, the app checks the SSH key before sending the file and
  again before saving it. Both steps require the same key the app had when
  you chose the file. If the key was missing or has changed, check it on the
  Devices tab and choose the file again. These verification messages stay
  on your computer even when you share error details. The app can try a
  new address you add for the same verified headset. On Windows, the app
  can retry an interrupted transfer once before saving. You can cancel
  after reloading the app. The app rechecks the selected file just before
  sending it. If the file changes or moves while waiting or copying, the
  app keeps the previous copy and asks you to choose the file again.
  Error details for reading the selected file omit its name.
  You can select thousands of files at once. The app names any it skips
  and sends the others. Game ZIPs with names that start with a dot can still
  be added to your library. **Open** tells you which program or file is missing
  and what to do next. Tested with simulated connections and missing programs.

- **Media player** on your computer now offers **Install DeoVR Classic…** for
  online VR video. Confirm the headset name to ask Steam to install the free
  player there. You don't need it to play your own files.

- **Phone notifications** now show new messages in a chat that already has a
  notification on the phone. Before, only the first message in a chat could show,
  and none if the chat's notification was there when the phone connected. If phone
  notifications are already on, restart the headset after updating, then open
  **Tools → Phone notifications** in the updated app. Tested with a simulated
  phone and KDE Connect 24.02 on a PC, not yet with a real phone or on a Frame.

- **Copy to this computer** checks its settings again if you switch headsets
  while they load. An earlier reply can no longer undo what the checkboxes
  show after you save a change. Copy and Resume commands run only once.
  If turning off automatic copying fails, a retry now respects a later
  decision to turn it back on in another window. If turning it on fails,
  Settings reports the problem and checks the saved choices again.
  Screenshots and clips you saved by hand stay deleted if you remove them,
  even when another window checks for captures or changes the other
  automatic copying switch at the same time.

- **Live video** now says when switching headsets or starting another view
  interrupts startup. It used to report a 20-second wait even when the stream
  ended right away.

- **Show Server Log** keeps recent diagnostics without carrying the entire log
  from one desktop session to the next. When the server starts and its log is
  over 1 MiB, it keeps the latest 256 KiB. The log can still grow during a session.

- **Your privacy choices** no longer change if their file is damaged or can't be read.
  Before, usage statistics counted as on again, even if you had turned them off. Now
  no statistics, compatibility results or error details are sent then, and the page says
  what to do. Events that couldn't be deleted when you turned a choice off are no
  longer sent if you turn it on again. If the reply to a change is interrupted,
  the page checks what was saved and marks the choices as unconfirmed until
  it can read them.

- **Your SSH config** is now left alone in more cases: unless everything between the
  marks of Frame Control's own block is a plain setting or a comment, nothing in the
  file is changed, and Frame Control says why. Before, some unusual spellings of `Host`
  and `Match` were missed there.

- **Your privacy choices** and your contact email no longer depend on which headset is
  in use. Before, if the headset changed in the same moment, the boxes could look
  unticked although sharing was on, or a change could be refused. Saves and
  removals now run in order, and a report updates your saved address without
  replacing a draft. The page warns before reloading while changes are pending.
  If a save stops Quit, the desktop app stays connected until you can quit again.
  Restart Server, updates and rollbacks wait for pending saves too.

- If the headset name arrives late, Frame Control clears the old app removal
  buttons, imported shortcuts, artwork dialog, desktop panel selection and
  media list. It closes Browse apps details so the old headset’s install and
  launch buttons can’t act on the new one. An install in progress stays visible
  when you reopen the listing. After installation, listings without a package
  name can find the installed app too. If the list is incomplete, you can
  check again without downloading the app twice.
  Meta’s Test again waits for the new headset’s
  installed apps and names the headset before restarting an app.
  Phone pairing, session cancellation
  and travel mode wait for a fresh check. Steam details keep your search and
  show fresh library actions once the headset answers. A status refresh keeps
  Install and Play disabled while Steam is answering. Reconnecting to the same
  headset keeps your unsaved phone notification choice, including App name only.
  Reopen VR mod to check the game again. A slow reply in Privacy
  no longer overwrites a saved choice or a contact email being edited.

- **Status, running games, your Steam games, clips and other lists** never show another
  headset's answer, even if another window has just switched. Tested with
  simulated headsets. Headset details now clear each storage or memory
  reading and its meter when the reading is unavailable.

- The **keyboard and trackpad** no longer start by themselves next time if turning
  them on was refused, for example because another window had just switched headsets.
  On a computer, wait for the headset name before typing. Switching headsets
  stops capture and clears queued input, even when two headsets share
  the same SSH alias. If a keyboard check fails or its reply is cut
  short, waiting text stays on this computer until you choose **Try again**
  for the same headset. If delivery is uncertain, check the headset before
  typing again. Frame Control won't resend the attempted text. Live Control
  and the keyboard release held keys and buttons before another window
  types, even after a lost reply, reload or address edit. If that fails,
  choose **Try again** to release them first. **Send shortcut** sends the
  whole combination together. An interrupted shortcut won't type a stray
  letter, even if the active panel changes. While earlier text finishes,
  captured keys wait in order and **Esc** still ends capture.
  Turning Control off cancels waiting key presses and clicks.
  Unsent text waits until you turn Control back on. If the view or panel
  changes, return to the original target and choose **Resume text**, or
  choose **Discard text**. Text entered while connecting waits for the
  app check. Enter and clicks wait behind text and are canceled if the
  destination changes, even during a retry. If Headset view still reports
  a different app, return to the original app and choose **Check app and
  resume**. That check applies to the waiting text. You can type in another
  app afterward and use Headset view even when Desktop lists no panels.
  A waiting click keeps the pointer movement that came before it, including
  when the trackpad has captured your mouse. If delivery is uncertain,
  waiting clicks are canceled. Headset view checks the app before a new
  paste if the previous focus is out of date, even after switching views
  or discarding text. An old Desktop picture can't redirect a paste.
  An interrupted paste won't resume on a different display just because
  the window ID matches. You can type in a native app with Desktop panels
  open behind it. If the check fails before any text goes out, choose
  **Check app and resume** to try again.
  Control checks the app again before continuing an interrupted paste.
  Desktop can still capture a visible panel when another window is hidden
  or takes too long to respond.
  If Control can't start, turn it on again. Return to Headset view and
  choose **Check app and resume** for text you typed while connecting.
  Long pastes keep all their unsent lines for retry. Live Control keeps
  every key press and release in order while another window finishes typing.

- **Linux apps** refreshes quick picks when a headset is identified or switched.
  Apps already installed for all users stay off the list. If the list
  can't be read, choose **Check Linux apps** to retry. You can still
  install an app by entering its Flathub ID.

- **Report a problem** no longer gives the SteamOS version of the headset you used
  before. It gives the one you're on, or says it isn't known yet.

- **Opening or reloading the page**: it now waits until it knows which headset
  it's on, usually a fraction of a second, and only then asks a headset for
  anything. If another window switched headsets in that moment, a button could
  act on the wrong one. That was the gap **Live view**, **Decky** and the **VR
  panel** still had right after loading. If it takes longer, the page says it's
  loading, and after a few seconds it goes on without waiting. Tested with
  simulated headsets.

- **Home** clears the old headset's status and VR readings on a switch.
  Volume and mute wait for a fresh audio reading. If the headset name
  arrives late, Control Center keeps your unapplied volume and Android
  display keeps the density you typed. If the instance changed, choose
  which one to use before applying the density. Loading your apps no longer
  moves the Home volume slider back after you adjust it. Mute waits for the
  new reading before accepting another change, even across a reconnect.

- **Apps** checks what's installed when a headset is identified or switched.
  Featured apps, Meta and Quest wait for that check before offering an
  install or import. If the check fails, choose **Check installed apps**
  to try again without starting a download. If the headset changes address
  mid-check, Apps checks again when it reconnects.

- **Live view and screenshots** only show the headset the page is on. If another
  window had just switched headsets, a picture could come from the other one. Now
  it's refused. Live isn't covered while it shares the picture of a running OBS
  stream. Saving and renaming a headset during an install keeps the current
  headset visible until the install finishes. You can still capture the
  headset view while you wait. If Set Up Connection saved the headset
  during the install, you can select it in Devices afterward.
  Tested with simulated headsets.

- **Your SSH config** keeps every other entry when Frame Control saves a headset in it.
  Before, a character in an old encoding, such as an accent in a comment, made the app
  take the whole file for empty, and pairing in **Set Up Connection** then replaced your
  other entries. If the file can't be read, or something else is between the marks of
  Frame Control's own block, nothing is changed in it now, and setup says why.

- **Sources** keeps the GitHub access token you're typing when a search or
  refresh finishes. It isn't saved until you choose **Save**. Closing Sources
  or switching headsets clears the unsaved token.

- **PC in the headset** on Windows lets you switch monitors without taking
  off the headset. Choose **Show** beside **Switch screens in VR**, then
  pick a numbered display in the panel. If that screen disconnects, the
  panel tells you which one it switched to. You can still share just one screen.

- **Decky**, the **VR panel** and **Optional VR software** follow you when you
  switch headsets. They used to keep the old headset's details and the box you
  had ticked, so **Remove**, **Install** and the other buttons could then act on
  the new headset. Once the page knows which headset it's on, they now start again
  after a switch, Decky and the VR panel read the new headset by themselves, and
  the questions name the headset they're about. If another window then switches
  while a question is open, answering yes does nothing on the new headset. The
  moment right after a page loads isn't covered yet, as before. Tested with
  simulated headsets.

- **Your list of headsets, imported apps and screenshot copying** aren't replaced any
  more if their file is damaged or can't be read. Before, the app went on as if there
  was nothing, and its next save wrote over the file. Now a copy of a damaged file is
  kept, and one that can't be read is left alone. A change to a headset that can't be
  saved is undone, and the app says why. A headset's saved SSH key is only replaced by
  one that you've checked.

- **Finding the Frame** follows the same rules in the desktop, iPhone and Android
  apps, and no longer depends on `frame.local`. If the address you typed or last
  used doesn't answer, the app looks for the Frame's own announcement, the last
  IP that worked and `frame.local`, then scans your local network, and uses an
  address that actually answers. The iPhone and Android apps do this whenever
  they connect, but a paired iPhone app scans only from its first automatic
  retry. The desktop does it in **Set Up Connection**, which doesn't scan, and in
  **Find on this network**, which scans only if it has the Frame's SSH key saved. A
  Frame set up on another SSH port is looked for on that port too. A paired Frame
  found at a new IP must still show the SSH key you accepted. The iPhone app now asks
  you to confirm that key before it first connects. Before the desktop's setup wizard
  opens a terminal for an address, it shows the address and port, and asks. See
  [How the apps find the Frame](docs/finding-the-frame.md).

- **Setup in a terminal** finds the Frame by IP as well as by name, and asks if
  more than one may be answering. It shows the address and asks before it uses
  the Developer Mode password, and saves the `ssh frame` alias once a login has
  worked. `scripts/connect.sh` runs the same setup if Python 3.9 or later is
  installed; without it, it finds the Frame as before. See
  [How the apps find the Frame](docs/finding-the-frame.md).

- **SteamVR stream check** in the Windows and Linux Wireless Adapter doctors
  compares your PC's network traffic at pairing, at launch, after a dropout and
  after recovery, so you can see whether Wi-Fi, the dongle or both were sending.
  It can't prove which one carried the SteamVR stream. It can also compare two
  bitrate settings on the same scene, using numbers you copy from Steam Link.
  Checked with real network counters on a Linux PC. Not tried with a Steam
  Wireless Adapter or during a SteamVR session.
  [How it works](docs/wireless-traffic.md).

- **The offline banner** now clears as soon as the page hears that Frame
  Control has reconnected after a server restart. Previously it could remain
  visible for up to eight seconds while the header already said **Connected**.

- **Report an APK** keeps your unfinished report on this page if another window
  switches headsets. Switch back and open the same app and version, or choose
  the draft under **Report an APK**. Nothing is sent until you save. Cancelling
  the report or reloading the page discards the draft.

- **Microphone & audio routing** in Control Center compares the Frame's audio
  before and after you switch apps, open the dashboard, join a call or
  reconnect. It shows which outputs, microphones and app streams changed. It
  only reads, and can't tell whether anything was audible. Taking a reading
  works on a real Frame, but comparing across those changes hasn't been tried
  there.

- Closing the **Android phone screen** while a frame is being sent no longer
  shows a “Phone video ended” error. Tested with a simulated phone.

- **Travel mode** no longer says it's off when SteamVR hasn't confirmed it. If
  SteamVR stops answering while you turn it off, the card says so and lets you
  try again, and an old error clears once SteamVR confirms it's off. Tested
  against a simulated Steam client. The fix hasn't been tried on a headset, and
  tracking in a moving vehicle is still unverified.

- **Phone notifications**: Turn on works on a Frame that has never had KDE
  Connect. It used to fail every time with "KDE Connect isn't on the Frame yet"
  unless you had already used Frame Control's keyboard or trackpad.

- **Phone notifications**: KDE Connect on the Frame no longer crashes when
  the phone drops off Wi-Fi, or clears a notification, while that
  notification's icon is still arriving. A tester with a Samsung foldable hit
  this. It's a bug in the KDE Connect version on the Frame. Approving a phone
  no longer makes it send all its notifications again about 20 times, and the
  phone never gets the Frame's pointer, clipboard or files, not even for a
  moment. If KDE Connect stops anyway, phone notifications start it again
  within seconds.

- **Wireless display** in Frame Control in VR can receive video and stereo
  audio directly on the headset. After approving a sender, you can enable
  sound and supported pointer or USB keyboard controls separately. The
  receiver reorders packets and skips damaged pictures. A Linux test sender
  worked on a physical Frame with some frame loss. Real Galaxy and Windows
  senders still need testing.

- The experimental [Android phone screen](docs/phone-screen.md) in VR
  mirrors an Android 11+ device over trusted Wi-Fi, with optional touch
  control. Wireless debugging grants broad access to the phone.
- The VR panel adds [Bluetooth call controls](docs/headset-app.md#phone-calls-experimental)
  for one hands-free phone. Answer, decline, hang up or request Frame audio
  for the current call. Tested with a simulated phone. Live calls and audio
  on a physical phone remain unverified.

- **Send to Frame** shows copy progress again, and **Cancel** works during the
  copy, on Linux computers with rsync 3.5 (for example Ubuntu 26.04). rsync 3.5
  adds a unit to its progress numbers, which Frame Control didn't recognise.

- Phone notifications in the headset (off by default): pair an Android phone
  running the KDE Connect app in **Tools → Phone notifications** and see its
  notifications, incoming and missed calls in SteamVR. Choose **App name only**
  while streaming. A paired phone can't control the Frame's pointer, clipboard
  or files. Call controls use the separate Bluetooth connection.
  [How it works](docs/phone-notifications.md).

- **Travel mode** for planes, trains and cars (Tools → Travel mode, or search
  "plane" in Control Center; desktop, iPhone and Android). One button turns on
  SteamVR's own vehicle tracking, so screens drift less while the vehicle moves.
  It stays on when the headset sleeps (SteamVR would otherwise switch it off on
  every wake), until you turn it off or restart the headset. Tested on a real
  Frame sitting still, not yet in a moving vehicle. The
  `internal.enableTravelMode` command shared online doesn't switch the live
  tracking on current SteamVR; see [Travel mode](docs/travel-mode.md).

- **OBS on another computer** now supports encrypted SRT directly from the
  headset. In **OBS setup**, choose **Another computer on my network**, enter
  the receiver's private IPv4 address, and open the private URL in OBS before
  starting. For trusted networks you can also choose an unencrypted UDP relay.
  This computer remains the default. Neither path needs Frame Control to
  decode video when Live is off. See the [OBS guide](docs/obs-headset-source.md).

- The local OBS headset view now arrives in about 0.9 seconds instead of 0.9–2.4
  (median 1.35 s). The Frame sends a keyframe every half second instead of
  every two, and its muxer no longer holds back sound. Measured on a real Frame
  into OBS 32.2 on Linux, 8 runs per side. Smoothness from 0.4.73 is unchanged.
  The OBS guide, website guide and the app's **OBS setup** explain how to line
  up a camera (**Video Delay (Async)**) and microphone (**Sync Offset**).
  Windows and macOS OBS were not measured.
  [Latency measurements](docs/evidence/obs-latency-2026-12-19/README.md).

- After your headset first connects, the desktop app suggests what to do next:
  install a game or app, send a file, or get help on Discord (or Report a
  problem). It shows once, never on top of Set Up Connection, and not at all
  if you've already installed something or sent a file. The Discord and
  thank-you cards never share a launch with it.

- A one-time thank-you in the desktop app on the fifth day you use it, asking
  what you'd like to see or improve. Answer there and then, typed or spoken
  (voice input turns speech into text on your computer; the first use downloads
  a 44 MB speech model), or later with Report a problem or the feedback form.

- The desktop app invites you to the Frame Control Discord and to star the
  project on GitHub, once per version: after first-run setup (never on top of
  the Setup Wizard or the privacy notice) and on the first launch after an
  update, with a What's new link. Not now closes it for that version.

- OBS guide, website guide and the app's **OBS setup** now say that Windows needs
  Frame Control 0.4.67 or later for **Start OBS source**, and list checks for a
  blank OBS source: the Sending status, Media Source settings, reopening the
  source, an idle headset and the Window Capture method (OBS 33 names).

- Link the new [Frame Control Discord](https://discord.gg/eq8VMhqGYw) for questions,
  help and chat: **Help → Join the Discord** in the desktop app, Settings →
  Privacy & updates and the Report a problem dialog in the app (desktop, iPhone
  and Android), the website header, footer and feedback page, the README and
  the GitHub new-issue page.

- Let the exact managed Emuchievements plugin unload cleanly after its child IPC peer closes.

- Add experimental NxNative games for Steam Frame: private user-added web
  catalogs, URL lists, EmulationStation lists and mounted network folders;
  verified prepared APK/data installation with progress and Steam shortcuts.
  No ROM sources, games or keys ship with the app. Metroid Dread 2.1.0 has
  remote gameplay, focus, checkpoint persistence and suspend/resume evidence.
  Physical controller feel and worn comfort remain untested. Typed black texture
  fallbacks restore Dread shading; an intermittent title-movie startup stall
  still needs a cold restart.
- Add Celeste 1.4.1.1 preparation and renderer fixes, with visible Frame gameplay,
  audio and cold save reload after an APK update. Add a separate LÖVE preparation
  path tested with Balatro gameplay and cold saved-run continuation. Wonder
  still has black foreground/player rendering; Pokopia remains experimental and
  Odyssey needs usable decrypted inputs. User-supplied game content stays private.

- Bring Games browsing and Steam search closer to Steam's store: show useful
  titles before a search, page through full result counts, filter and sort the
  catalog, and show regional prices, discounts, ownership and Frame ratings in
  compact rows. Game details now include Steam trailers, screenshots, review
  summaries, tags and VR requirements. Purchases still happen on Steam.
  [Screenshot comparison and scorecard](docs/evidence/steam-hill-climb/README.md).

- Add the Frame simulator, `scripts/frame-sim.sh`: the fake Frame kept running
  on 127.0.0.1 under the `frame-sim` SSH alias, for trying the app, scripts and
  smoke test without the headset. It adds a test-picture headset view, live view
  and recording, `vrcmd`, a proximity sensor, and arm64 launches on x86-64.
  Simulator smoke results are marked and refused by the release gate.
  [Frame simulator](docs/testing.md#frame-simulator).

- Fix smoke cleanup skipping orphan metadata and Steam shortcuts after a test
  title directory was already removed. Sweep and verify all six exact reserved
  smoke IDs; preserve similarly named titles. Make `scripts/frame-smoke.sh`
  work with POSIX sh and Python 3 without zsh, including from another working
  directory. Local regressions cover both fixes; no new headset run.

- Skip backup saves and settings reached through a symbolic link anywhere below
  the home folder, and recheck paths before packing each file. Local synthetic
  tests cover redirected Proton prefixes and links changed after discovery;
  concurrent filesystem changes can still race the checks.
  [Backup layout and limits](docs/backup-and-recovery.md).

- Import a base APK with supported native-library or asset splits from a local
  Android backup or XAPK/APKS/APKM bundle. Check package and version before
  install; refuse resource, code and feature splits and device-variant sets.
  This route has local fixture coverage, not a real split-game headset test.

- Save Steam screenshots under a separate folder for each headset, Steam
  account and game. Equal screenshot filenames no longer overwrite one another;
  existing files in the old flat folder are left in place.
  [Copying guide](docs/recording.md).

- Keep Steam clip exports separate for each headset, Steam account and nested
  recording session. Manual export and automatic copying use the same folders;
  existing flat exports stay untouched and do not mark unrelated clips saved.
  [Recording guide](docs/recording.md#steam-clips).

- Compare two explicit Windows Wireless Adapter doctor reads in local memory.
  Highlight exact PnP instances and known state changes after a dropout;
  incomplete inventories stay unknown. A Forget button clears the comparison.
  No adapter setting changes or report uploads are made.

- Add recovery steps to the Windows Wireless Adapter doctor for streams that
  drop as they start and dongles that will not reconnect. Compare exact PnP IDs
  and test one connection condition at a time. In-app disable/re-enable remains
  deferred until an active Steam adapter instance can be identified safely.
  [Guide and limits](docs/windows-wireless-doctor.md).

- Add an explicit host window-switch button to whole-display panels: Alt-Tab
  on Windows and Command-Tab on macOS. Single-window panels keep their own
  source, so the button is hidden there.

- Enable the in-app OBS source Start/Stop control on Windows. A control pipe
  lets the Python relay close its SSH child on Stop, app quit or parent exit;
  add a short [Discord guide](docs/streaming-to-discord.md).

- Add a read-only wired connection doctor for a PC using the Frame's observed
  USB-C network: show the local route, SSH port and pinned-key login result
  without changing IP, host keys or headset settings.
  [Usage and limits](docs/wired-connection.md).

- Start the Android app catalogue without waiting for the headset's installed-app
  list. Browsing remains available if that status request is slow or fails;
  installation still waits for a confirmed list to avoid duplicate installs.

- Verify the packaged OBS Start and Stop control with a real Frame, and record
  37.600 seconds of headset mirror video and non-silent output audio in OBS.
  Listening, sync and active passthrough remain unverified.
  [Test record](docs/evidence/obs-media-source-real-2026-10-25.md).

- Bundle the OBS source helper in Linux and macOS installers and add a
  **Capture & Live** Start/Stop control. The app selects the active Frame and
  closes its SSH stream on a headset switch or app exit. A real Frame stream
  reached OBS with video and non-silent audio; listening and sync remain
  unverified. [Setup and limits](docs/obs-headset-source.md).

- Add a source-checkout helper that sends the Frame's SteamVR mirror and
  default-output audio to a local OBS Media Source. A real Frame supplied a
  4.021-second H.264/AAC stream to a Linux receiver; OBS playback and sync
  remain unverified. [Setup and limits](docs/obs-headset-source.md).

- Link emulator setup guidance from Store → Emulators. Existing Steam library
  shortcuts and artwork cover Android apps and sideloaded titles; Android ROM
  transfer still needs a verified per-instance workflow.
  [Guide](docs/emulators.md).

- Record the current Frame OS mirror and charge-limit checks. Active
  passthrough in the mirror is still unknown; this build has no supported
  user-writable 80% charge-limit control.
  [Headset evidence](docs/evidence/round3-headset-2026-10-25.md).

- Add Windows Tools → Wireless Adapter doctor: an explicit read-only PC snapshot
  of distinct Wi-Fi Direct PnP instances, presence/link state, PC Wi-Fi and
  reported channels/bands, with possible 2.4 GHz overlap guidance. Unknowns stay
  visible; no adapter disable action is offered because an unused instance
  cannot be identified reliably. No headset access or settings changes.
  [Sources, verification and limits](docs/windows-wireless-doctor.md).

- Add a Linux PC Wireless Adapter doctor in Settings and Devices, with a source
  CLI and local JSON report. Select observed hardware without assuming Valve
  IDs; inspect USB/interface presence, driver/module binding, udev/permissions,
  rfkill, channel/band and network manager evidence. Missing evidence stays
  unknown; all checks are read-only and never contact the Frame.
  [Usage and verification limits](docs/linux-wireless-adapter-doctor.md).

- Add Linux Tools → Steam desktop sharing: request `steam -pipewire` only after
  checking Steam is not running, or open KDE Application Permissions with
  instructions to revoke a verified Steam screen-sharing session manually. No
  automatic permission reset, Steam restart, or headset access. Frame Control
  Linux capture remains disabled; live portal behavior is unverified.
  [Usage and limits](docs/steam-pipewire.md).

- Use gamescope's input for the keyboard and trackpad, following the focused
  headset panel without installing an input service. Start KDE Connect only for
  accents and emoji, keeping queued text ordered and cancelling it on headset
  switches. Retain intended-headset checks before starting either control and
  prevent Unicode helper startup from deadlocking with a headset switch.
- Keep accepted keyboard text when the Unicode queue is full: reject new batches
  before sending their clicks or keys, and count in-flight text toward the limit.
  Retain unsent text after helper failures/timeouts, report the error and resume
  it with Try again. Clean up failed workers without touching a new headset's queue.
  [Current verification and device limits](docs/evidence/pad-gamescope-2026-10-24.md).

- Keep media playback running when SteamVR refuses the optional theatre dark
  surround, including a retry after standby. Log the refusal and play without
  the surround. Overlay teardown attempts every owned handle and always calls
  OpenVR shutdown even if a handle fails to close.

- Check the desktop server's single-instance lock before starting background
  downloads, so a second server exits cleanly with the existing "already
  running" message.

- Recheck saved spatial layouts on SteamOS 0.5.6 / SteamVR 2.18.2 (issue #31).
  Read-only probes expose some panel geometry, but safe restoration of
  Steam/gamescope docking and positions remains unverified. Record exact API
  results and a reproducible probe; saved layouts remain unavailable.

- Record packaged v0.4.17 Desktop Capture succeeding on a mapped nested KDE
  compositor on a real Frame with SteamOS 0.5.6. Headset overlay visibility was
  not established; this is evidence, not a new fix or resolution of issue #73.

- Correct the Return to Game Mode help text: Frame Control selects the switch
  supported by the headset's SteamOS build, including `steamosctl` on current
  Frames. The button's behavior is unchanged.

- Distinguish an unreadable gamescope panel list from a confirmed empty list in
  Desktop Capture and Control (issue #73). Failed discovery now asks users to
  check SteamVR and report the exact message and SteamOS version, rather than
  claiming no panel is open. This does not establish a new capture fix.

- Add an opt-in desktop low-battery alert without starting a family session.
  Existing status reads confirm low charge and drain; recovery hysteresis and a
  ten-minute cooldown limit repeat alerts. Off on page open/headset switch;
  pauses with hidden-page status refreshes. No extra polling or headset changes.

- Clarify first-time desktop downloads, installation and opening on the website
  and README, including CPU choices, unsigned-app warnings, pairing fallback
  and the source-only iOS build. Keep section navigation available on mobile.

- Treat headset aliases and other CSV metadata as plain text in power and heat
  exports, so spreadsheet formula prefixes cannot run when a report is opened.

- Add desktop Tools → Power & heat report: bounded read-only one/five-minute
  observations with progress, stop and HTML/JSON/CSV downloads. Received samples
  survive stop, disconnect and headset switch, labeled incomplete and tied to the
  original headset. Shared sampler/report modules ship with the app; no power or
  thermal controls are added. Download before replacing a report or quitting.

- Fix Return to Game Mode misidentifying full Plasma Desktop Mode when its VR
  overlay also runs gamescope (issue #142). Session targets now determine the
  mode; conflicting or incomplete evidence stays unknown. Use SteamOS's
  `steamosctl` switch when available, with older selector commands retained.

- Export read-only power and heat observations to an offline accessible HTML
  report with JSON/CSV downloads. `--html FILE` limits sessions to ten minutes;
  Ctrl+C saves received samples with an explicit incomplete state. Units,
  unknown counts and sources remain visible; no headset controls are added.

- Add a guarded `frame-doctor.sh --plan` with read-only, evidence-specific next
  steps and explicit local baseline reports for before/after diagnostics (issue
  #34). Restart risk blocks plans/comparisons; no automatic repairs, password
  changes or headset security changes are performed.

- Recover a tagged release upload when GitHub temporarily displays its draft
  as `untagged-…` after an edit, without creating a duplicate draft or
  silently retrying unrelated upload failures.

- Import standalone APK/OBB backups from XAPK/APKS/APKM archives through the
  existing preview and game-data setup flow. Unsafe archives, split sets and
  Android/data restores are refused with guidance. This does not establish RE4
  compatibility or diagnose its reported failure (issue #102).

- Add `scripts/frame-power-sample.sh`, a bounded read-only SSH sampler for
  battery, CPU, named temperatures, fan and available power rails (issue #52).
  JSON samples/summaries and CSV exports retain explicit unavailable states;
  active smoke-test locks stop measurement. No power settings are changed.

- Show saved Android compatibility reports on store search cards and app details.
  Reports refresh in the background, so a stalled database or credential lookup
  cannot delay search. Warnings allow installation; build compatibility blockers
  still apply. Public copies use this computer's reports, not private shared ratings.

- Fix two cases where optional diagnostic logs could retain part of a headset
  display name or an SSH host name, while preserving existing privacy redaction
  (issue #81).

- Keep the full host-key recovery explanation readable in Devices, including
  long addresses, and remove doubled punctuation from the connection tooltip
  (issue #87). Refresh stays within the header and switching headsets selects
  the new headset's details.

- Fix experimental PC screen capture on Windows builds whose streaming libraries
  lack Windows Graphics Capture. Whole screens use Desktop Duplication; individual
  windows are hidden with an explanation instead of failing when shown. A Windows
  VM streamed a real desktop to the Frame; physical input remains unverified.

- Add read-only battery health in Tools: charging state, temperature, cycle count,
  and available capacity with explicit unknown states. The parser was checked
  on a real Frame; the connected desktop UI was tested with synthetic readings.

- Add Tools → Game storage: read-only headset filesystem capacity and Steam
  library/game install-size breakdown, with unknown sizes, partial inventories
  and permission/missing-drive states. Includes instructions for Steam's own
  Move UI; Frame Control does not move or delete game files. The read-only
  parser was checked on a real Frame; the connected UI and game moves were not.

- Add `scripts/frame-doctor.sh` for read-only setup and pairing diagnostics,
  with verified SSH identity, private summaries and actionable next steps
  (issue #34). Connection steps links to the diagnostic guide. Repairs remain
  manual; restart-loop evidence stops deeper diagnostics. The real Frame
  verified the SSH connection and safety stop; deeper checks were skipped.
- Fixed headset smoke cleanup reporting success while a smoke-title process
  could remain running after its files were removed. Cleanup now stops and
  rechecks processes tied to exact reserved test-title paths, uses PID handles
  for safe TERM/KILL escalation, and records stopped PIDs. Unrelated titles and
  shared Wine services are left alone. Verified with local Linux process
  regressions and a 13/13 real Frame smoke run that stopped five test-owned
  Proton process PIDs before removing the Windows test title.

- Keep failed automatic screenshot and clip copies visible after three attempts.
  **Resume** and **Copy everything now** allow another try without restarting;
  headset switches cannot use another headset's list or saved-file history.
  [Copying guide](docs/recording.md).
