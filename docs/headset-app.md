# Frame Control in the headset

**Experimental, Frame OS 0.5.6 and 0.5.7.** Tools → Frame Control in VR installs a local
panel in SteamVR's dashboard. It is a way to reach Frame Control while wearing
the headset, independent of Decky's Quick Access Menu. The panel starts only
after you opt in; its server binds to `127.0.0.1` and it uses a normal user
service. Installation leaves the root filesystem and Steam client files unchanged.

[Android phone screen](phone-screen.md) mirrors an Android 11+ phone over
trusted Wi-Fi with optional touch control. Pairing uses Wireless debugging
and grants broad access to the phone. Prepare the tools before travelling.

The optional [Wireless display](miracast-receiver.md) receiver starts off.
It asks for the Developer Mode password each time you start listening.
Only its Wi-Fi Direct helper needs `sudo`. Video stays on the headset.
A physical Frame accepted video and stereo audio from a Linux test sender.
Sound and input start off. A real Galaxy remains unverified.

The companion copies its bundled UI over the existing trusted SSH connection.
On the Frame, `frame-control-headset.service` runs a loopback server and one
Chromium app window on gamescope. The window receives a dedicated `STEAM_GAME`
id, so SteamVR registers `valve.steam.desktopgame.2001947813` as a dashboard
panel. **Show in SteamVR** requests that dashboard tab; the wearer can select
it again from SteamVR's dashboard. Closing the panel stops its browser and
server. The service is not enabled at boot.

**Steam bar shortcut** is off by default. Turn it on to add an **FC** button
to Steam's bottom bar while the panel runs. The button requests the same
dashboard tab as **Show in SteamVR**. It uses Steam's local debug interface
and needs room on the bar. If the bar has changed or the button is missing,
select Frame Control in the dashboard. Turning the shortcut off or closing
the panel removes the temporary button. The on/off preference survives a
panel restart and is cleared when you remove the panel.

**Live metrics** reads battery, the hottest reported sensor, fan RPM,
CPU use, GPU clock and memory every five seconds while open. CPU use needs
two readings. Expand **Other sensors** for individual temperatures.
An unavailable reading means the headset didn't supply a usable value.
These controls only read sensors and leave the fan and power settings alone.

The page shows battery, free home storage and SteamVR status.
The **Large status screen** uses large read-only values for battery, SteamVR,
free home storage and Frame OS, with a refresh button and clear unknown values.
It is an at-a-glance view, not a crash diagnosis or a Decky plugin page.
The headset must still be worn to verify that a person can see and use it.

The page can request SteamVR's main Game Mode dashboard, list and force quit a running game after an
unsaved-progress confirmation, save an OpenVR screenshot to
`~/Pictures/FrameControl`, and record the SteamVR mirror to
`~/Videos/FrameControl`. Recordings have a 20-minute limit and use a separate
work folder from desktop Frame Control's recorder; they may have no audio if
the monitor source is unavailable. Captures made in standby can be dark.

The page also discovers extensions from
`~/.local/share/frame-control/extensions` and opens them in sandboxed iframes.
It offers the version 1 read-only `capabilities` and `status` bridge from
[the extension guide](extensions.md). Installing an extension still means
copying its folder to the Frame; the panel does not download third-party code.

Select **Plugins** to open [Decky panels](framey-loader.md). The sidebar
lists installed plugins. Star favourites to keep them at the top or choose
**Reopen** to return to the last plugin. **Details** shows the compatibility
notes and the option to remove a managed plugin. The official store can
install and update plugins when the optional Decky Loader is running.

A compatible plugin's controls run in a sandboxed iframe. Its backend runs
as your Frame user. The [compatibility table](framey-compatibility.md)
lists the specific behavior checked for each version. See the
[author guide](frame-plugin-author.md) for plugin and extension development.

The shortcut, updated navigation and live metrics have offline browser
and fixture checks. Steam's actual bar layout, physical controller input
and legibility in a worn headset still need verification.

The per-run UI key is passed in the URL fragment, removed from the address bar after load,
and sent in the `X-Frame-UI` header. The key is absent from the HTTP request
line and server log. The usual host/origin and anti-framing checks still apply.

## Phone calls (experimental)

Pair one phone in Bluetooth settings and enable **Phone calls** for the
Frame on the phone. Leave the Frame mic and speakers selected in SteamOS.
Open **Phone calls** in the VR panel and choose **Enable for this session**.
The panel checks the existing hands-free connection. No caller names or
numbers appear. Incoming alerts appear inside this panel only.

Choose **Answer** or **Decline** for an incoming call, or **Hang up** during
a call. Answering may open the microphone and play the call aloud. If the
phone keeps the sound, choose **Use Frame mic and speakers** when offered,
or select the Frame in the phone’s audio menu. Check the phone if the
panel cannot confirm both audio links. Manage multiple calls on the phone.

**Turn off controls** or close the panel to stop checking for calls. This
leaves the call and its current audio route alone. Use the phone to switch
back. Frame Control does not pair devices, change audio defaults or install
Bluetooth services. Other apps, including screen recorders, may capture
system sound.

[Hardware and simulation results](evidence/phone-calls-2026-12-20.md)
cover Frame OS 0.5.7 capability checks and a simulated phone. Calling with
a physical phone and audio quality remain unverified.

## Real Frame test, 2026-10-25

On Frame OS 0.5.6, build `20261022.6153909`, the opt-in install started the
user service, served `/headset`, read live `/api/status` from the browser, and
registered a mapped Chromium window with SteamVR under the dedicated overlay
key. The server rejected a request with the wrong UI key. A read-only status
probe reported the user service running and the overlay registered.

The unworn headset was in standby (`activity_level` 3). SteamVR reported the
new overlay as `not_visible` even after `ShowDashboard`. An OpenVR stereo
screenshot was a uniform dark frame. The documented temporary wake attempt
(`power.turnOffScreensTimeout` 5 → 3600, `--handlewakeup`, `ShowDashboard`)
still left the overlay `not_visible`; the setting was restored to 5 and the
dashboard hidden. The X window's `xwd` image was black too. These observations
prove panel creation and page/API execution, **not wearer-visible pixels or
laser/controller input**. A worn-headset check is still required before
describing the panel as visually verified.

The test then removed the managed service and app bundle. Its unit became
inactive, port 47813 closed, the SteamVR overlay disappeared, and the Frame's
battery was 100%. Steam and SteamVR were left running. The browser profile and
extensions folder were deliberately kept.

A second test on the same build installed the expanded panel with the
`headset-glance` example extension. The headset's authenticated loopback API
returned live status (99% battery), discovered and served the extension, and
listed no running games. The Game Mode dashboard request succeeded; an invalid
force-quit app ID was rejected with HTTP 400. Screenshot and recording actions
saved a PNG and a 3.6 MB MP4 in the headset user's folders. The recording
reported an audio source. The per-run UI key was absent from the server log.
After another wake and dashboard request, SteamVR still reported the panel
`not_visible`. No wearer-visible screenshot or controller interaction was
obtained. The test removed its example extension and captured media, then
uninstalled the service. The unit, port, bundle and overlay were absent after
removal; Steam and SteamVR remained running.

## Remove

Use **Tools → Frame Control in VR → Remove**. If the companion is unavailable,
run:

```sh
ssh frame 'systemctl --user stop frame-control-headset.service; rm -f ~/.config/systemd/user/frame-control-headset.service; systemctl --user daemon-reload; rm -rf ~/.local/share/frame-control/headset/bundle; rm -f ~/.local/share/frame-control/headset/receipt.json ~/.local/share/frame-control/headset/server.log ~/.local/share/frame-control/headset/bar-shortcut.enabled'
```

That command removes only Frame Control's managed panel code. The Chromium
profile remains in `~/.local/share/frame-control/headset/profile` so local
extension data is not discarded. Inspect and delete that folder separately if
you no longer want it. Third-party extensions are in
`~/.local/share/frame-control/extensions` and are never removed by this tool.
