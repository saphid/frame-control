# Import existing sideloaded apps

Apps installed on a Steam Frame before Frame Control (through another Android
sideloader, manual Lepton scripts, Steam non-Steam shortcuts, Valve's SteamOS
Devkit Client, or Flatpak) do not have Frame Control metadata, so **Apps →
Installed** does not list them automatically.

**Import existing…** discovers those installs read-only and adds them to Frame
Control **by reference**. Original launchers, saves, files, Steam shortcuts, and
Lepton containers stay untouched.

## Steps

1. Open **Apps → Installed** and choose **Import existing…** (or **Import
   existing apps** when the list is empty). It is also available from
   **＋ Add / Install → Import existing apps** and **Games → Installed →
   Sideloaded → Import existing…**.
2. Frame Control scans the connected Frame read-only and shows:
   - **Ready to import**: selectable entries, with external Android/Lepton apps,
     active-account Steam shortcuts, and Flatpaks linked to an active-account
     Steam shortcut pre-selected as recommended. Use **Select recommended**,
     **Clear**, or **Rescan** as needed.
   - **Already in Frame Control & skipped**: collapsible list of apps already
     managed by Frame Control, already imported references, shortcuts belonging
     to a different Steam account, entries with missing targets, and ambiguous
     or unsupported entries, each with its reason.
3. Choose the apps you want and click **Import selected** (or **Cancel** to
   make no changes).
4. Imported apps appear in **Apps → Installed** with an **Imported** label and
   persist across reloads. Use **Filters → Imported** or search in **Filter your
   apps** (by name, package, source, Flatpak/Devkit ID, Steam account, or
   location). Imported non-Steam shortcuts, native desktop entries, and imported
   Devkit references not already listed under **Sideloaded titles** also appear
   under **Games → Installed → Sideloaded** in **Imported shortcuts & external
   apps**.
5. Open an imported app's details view (**Details** or **⋯**) to check its live
   status, run **Refresh status**, check a native app for updates, or choose
   **Remove reference…**.

## Update an imported native app

Some Linux apps have no Flatpak but come as a ZIP from their publisher, such as
[FramePlayerX](https://github.com/remotesojourner/frameplayerx). Use Frame
Control on your computer to update them where they are.

1. Close the app on the headset, open its **Details** and choose **Check for
   updates**. FramePlayerX needs no setup. For another app, first paste its
   publisher's **Install with Frame Control** link. Frame Control remembers it.
2. Check the headset, publisher's app name, link, ZIP filename, versions and
   folder before confirming. The ZIP downloads only after you confirm.

The new version goes in the same folder, so the Steam shortcut, its artwork and
its settings still work. Frame Control keeps regular files and links missing
from the download and preserves directory permissions. Hard-linked saves keep
sharing changes within the app, with a separate copy in the backup. If a hard
link extends outside the app or the ZIP would replace a linked file, the
update stops. Use the app's own installer in these cases or if the folder
contains a special file such as a named pipe.

The previous version stays next to it in `<folder>.frame-control-backup`.
The next update replaces only an unchanged backup that Frame Control recognizes.
If a different folder already uses that name or you edited the backup, move
it aside first. If the connection dropped during an update, choose **Check for
updates** before rolling back. If it reports an interrupted backup, the hidden
folder it names holds the previous version. The usual backup may be older.
To go back, close the app, move the new folder away and rename the folder
holding the previous version to the original name.

This works for an app that:

- was imported from a Steam shortcut that is **Ready to open**, and is in a
  folder of its own in your home folder
- has a matching [install manifest](web-install.md) for a `.zip`, with its
  `sha256` and `exe`. If the app name in the manifest differs from the Steam
  shortcut name, check the link or use the app's own installer.

Frame Control reads the installed version from a `VERSION` file in the app's
folder and never offers an older version. For a known version, the publisher
must provide a comparable version or release tag, and the ZIP's `VERSION`
must match the offer. If the version is unreadable or the launcher path leaves
the app folder unclear, the update stops. If the folder is clear but has no
`VERSION` file, Frame Control shows the installed version as unknown and
changes nothing if the download turns out to be the same. It follows the
publisher's latest release, so FramePlayerX betas come from the app's own
**Settings › Updates**.

The update stops, and leaves the installed version in place, if the app is
running, the download doesn't match its SHA-256, the folder holds mostly other
files, or the app, shortcut, publisher link or headset changed since the check.
For titles installed through Frame Control, open their install link again.

## What is discovered

| Source on the Frame | Kind | Safe Open in Frame Control |
|---|---|---|
| Steam non-Steam shortcuts pointing to Lepton / `.apk` / Android launchers (active Steam account) | Android / Lepton shortcut | Yes, via existing Steam shortcut (`steam://rungameid/<game_id>`) |
| Unmanaged `~/Applications/Android/<folder>/` without Frame Control `meta.json` (linked to a Steam shortcut) | Android / Lepton shortcut | Yes, via existing Steam shortcut |
| Unmanaged `~/Applications/Android/<folder>/` without a Steam shortcut | Android / Lepton folder | No (reference only) |
| Third-party APKs inside Lepton `compatdata/*/data/app` (including Lepton Development `3056000`) | Lepton container | No (reference only; warns about Lepton Development wipe behavior) |
| Other Steam non-Steam shortcuts (native Linux binaries, AppImages, Heroic/Lutris/Proton shortcuts) on the active Steam account | Steam non-Steam shortcut | Yes, via existing Steam shortcut |
| External Devkit games in `~/devkit-game/<id>` (without Frame Control metadata) | External Devkit game | Yes on the owning active Steam account, via existing Devkit `gameid` (`steam-devkit-rpc run-game`); skipped for other accounts or ambiguous multi-account state |
| Installed Flatpak apps (`flatpak list --app`) | Flatpak | Yes if matched to an active-account Steam shortcut; otherwise reference only |
| User desktop entries in `~/.local/share/applications/*.desktop` (not duplicating a Steam shortcut or Flatpak) | Native desktop entry | No (reference only; raw `.desktop` `Exec=` commands are never executed) |

## Safety and data preservation

- **Read-only discovery and import**: scanning and importing never write to,
  move, reinstall, or modify files on the Frame. Reference records are saved
  locally in Frame Control's per-user data directory (`imported-apps.json`),
  scoped per headset target.
- **No takeover or raw command execution**: Frame Control never executes a
  discovered shortcut's `Exe`, `LaunchOptions`, arbitrary shell path, or
  `.desktop` `Exec=` line, and never auto-launches apps or containers during
  discovery or import.
- **Safe open via trusted identity only**: **Open** is enabled only when the
  live Frame confirms an existing trusted launcher identity — an active-account
  Steam shortcut (`steam://rungameid/<game_id>`) or a valid Devkit game ID —
  and its target executable is present.
- **Headset and Steam account scoping**: references are isolated per headset
  target (`/etc/machine-id` one-way hash / device ID). Steam-backed shortcuts,
  Flatpak shortcuts, and Devkit references record their numeric Steam account
  scope (`userdata/<id>`). Separate Steam accounts on the same Frame can each
  import their own references independently without suppressing each other;
  when multiple accounts save references to the same app, cards show
  `Account #<id>` and removing one account's reference leaves the others
  intact. If you switch Steam accounts on the Frame, inactive-account
  references stay preserved with status **Different Steam account** and **Open**
  is disabled until that account is active again. If multiple Steam accounts
  exist while Steam is closed or does not report the active account, status is
  **Steam account unconfirmed** and **Open** is disabled.
- **Stale, missing, duplicate, ambiguous, and unsupported entries**: missing
  executables are flagged **Target missing**, changed shortcut targets are
  flagged **Shortcut changed**, removed shortcuts/folders are flagged
  **Missing on Frame** (without deleting the reference automatically),
  duplicate shortcut IDs, multiple shortcuts pointing to the same target,
  unmanaged Android or launcher folders containing multiple `.apk` files (or an
  unreadable APK / package-folder mismatch) are flagged **Ambiguous**, and
  symlinks escaping `$HOME`, reserved Devkit names, or malformed entries are
  flagged **Unsupported**.
- **Replacing a stale shortcut reference**: when a saved Steam shortcut's
  target changes on the Frame, Frame Control marks it **Shortcut changed** and
  disables **Open** rather than silently following the new target. Because the
  saved reference for that Steam account and shortcut ID is kept, **Refresh
  status** alone will not accept a new target and **Import existing…** will
  skip the entry as **Already imported**:
  - If the change was unintended, restore the original target on the Frame and
    click **Refresh status** to return it to **Ready to open**.
  - If you intentionally changed the launcher target, open the entry's details
    (**Details** or **⋯**), choose **Remove reference…**, and then run
    **Import existing…** again to track the updated shortcut.
- **Reference-only removal**: **Remove reference…** deletes only the entry from
  Frame Control's local `imported-apps.json`. The app, its original launcher,
  Steam shortcut, and saves remain untouched on the Frame.

## Limits and verification

- Does not migrate external installs into Frame Control's managed
  `~/Applications/Android/<package>/meta.json` format, does not manage custom
  Steam artwork or display overrides for imported references, and does not
  uninstall external apps.
- Apps installed inside **Lepton Development** (`compatdata/3056000`) are still
  wiped by Lepton when Lepton Development exits unless `LEPTON_NO_CLEANUP=1` is
  set in its Steam launch options (see [apks.md](apks.md)).
- Verified offline with unit tests, a synthetic offline Steam Frame filesystem
  (binary `shortcuts.vdf`, synthetic APKs, unmanaged Android folders, Lepton
  compatdata, Devkit, Flatpak, `.desktop`, multi-account/multi-headset
  switching, stale/missing/duplicate/ambiguous/corrupt cases, and SHA-256 tree
  preservation checks), and the real `ui/server.py` driven in headless Chrome
  (`tests/test_frame_existing.py`, `tests/test_existing_import_ui.py`). Updates
  run the real scripts on the same synthetic headset
  (`tests/test_import_release.py`). Not yet
  exercised against a physical Steam Frame headset.
