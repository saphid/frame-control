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
   status, run **Refresh status**, or choose **Remove reference…**.

## Custom artwork

Open the imported app's details and choose **Custom artwork…**. You can
preview or replace its cover, banner, background, logo and icon. Sign in to
the Steam account that owns the shortcut and choose **Refresh status** if
needed. An import without a Steam shortcut has no library artwork to edit.
If you change which game a shortcut opens, remove the old reference and
import the new game before choosing artwork, even for the first upload.

**Reset to Auto** restores what was there before the first upload for that
slot, including a picture you chose yourself or an empty slot. **Remove
reference…** does this for all five slots. Any newer edits or clears in
Steam take precedence. If Steam can't restore the artwork, the reference
stays so you can try again. If the original shortcut is missing or has
changed, refresh the app's status and choose **Forget without restoring
artwork…** to remove just the local entry. This leaves the shortcut and
saved originals on the Frame. If you import the changed shortcut again,
Frame Control keeps its artwork separate from the old originals. This also
applies when a different Android package uses the same launcher or a link
now points to a different executable.

If any Steam shortcut uses a cover, logo, banner or background as its icon,
Frame Control stops before changing that file. Choose a separate icon for
that shortcut in Steam, let Steam save it and try again. Frame Control keeps
icon files that another shortcut or a saved original still needs. If Steam
can't confirm which icons are in use, Frame Control leaves the files in
place. Open the shortcut in Steam and try again. Frame Control needs the
current icon path from Steam before it can replace or restore an icon.

If a saved original points to a library image that Steam no longer uses as
an icon, Frame Control copies that image before replacing or clearing it.
Even if you forgot the shortcut on one device, another device can still
restore its icon from this copy when the original path has changed.

Frame Control saves the original library images and the shortcut's original
icon path under `~/.local/share/frame-control/imported-artwork/` on the Frame.
The app's own folder and original icon file stay untouched. Keep the saved
artwork folder in place. If Steam rejected an icon upload, retry
with the same image before resetting it or removing the reference.

If a save was interrupted, wait for Steam to finish and reopen **Custom
artwork…**. If Frame Control still can't confirm the change and you want
the picture now in Steam, choose **Keep current artwork…** for that slot.
This leaves Steam untouched and archives the original in a `kept-` folder
on the Frame. If the archived icon points to a library image, Frame Control
saves a separate copy before replacing or removing that image. The next
upload will use the current picture as its original.
If someone edits the picture or starts another upload, reopen the picker
and check the artwork again before confirming.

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
- **Reference removal**: **Remove reference…** undoes [artwork changes](#custom-artwork)
  and removes the entry from the local list. The app, its launcher, Steam
  shortcut and saves stay on the Frame.

## Limits and verification

- Does not migrate external installs into Frame Control's managed
  `~/Applications/Android/<package>/meta.json` format, does not manage display
  overrides for imported references, and does not
  uninstall external apps.
- Apps installed inside **Lepton Development** (`compatdata/3056000`) are still
  wiped by Lepton when Lepton Development exits unless `LEPTON_NO_CLEANUP=1` is
  set in its Steam launch options (see [apks.md](apks.md)).
- Verified offline with unit tests, a synthetic offline Steam Frame filesystem
  (binary `shortcuts.vdf`, synthetic APKs, unmanaged Android folders, Lepton
  compatdata, Devkit, Flatpak, `.desktop`, multi-account/multi-headset
  switching, stale/missing/duplicate/ambiguous/corrupt cases, and SHA-256 tree
  preservation checks), and the real `ui/server.py` driven in headless Chrome
  (`tests/test_frame_existing.py`, `tests/test_existing_import_ui.py`). Not yet
  exercised against a physical Steam Frame headset.
