# Sync a player

Sync copies music from the Music Library to a mounted folder on Linux. A player, SD card, phone or USB drive can have its own layout. The library supplies the tags and artwork. Sync uses local files throughout. Only the optional Auto-Ingest step can contact identification services or add music to the library.

## First transfer

1. Choose **Sync** at the top of the desktop app. Select the player's music folder. MIXIE scans only that folder for tracks. When a new volume appears you can also save a device, use it once, dismiss the prompt or ignore the device.
2. Under **Folders & files**, choose how to arrange the copies. The default is **Album artist → Album → Title**. A guest artist can appear in the filename while the whole album stays in one folder. The example updates as you change settings. Multi-disc albums get separate disc folders by default. Duplicate titles get a disc, track or identifying suffix when needed.
3. Under **Compatibility**, choose the artwork for this player. For a Rockbox H2, **Use H2 settings** enables embedded JPEG artwork, **cover.jpg**, Track ReplayGain, single-disc tag removal and featured artists in titles. The default keeps the original artwork. Single-disc number and total tags are omitted from device copies by default. Music stays in its original encoding.
4. Under **Storage & discovery**, choose how much space to keep free. The default is 2 GiB. You can use MiB or a percentage instead. Start with trash cleanup off.
5. Select **Save profile** to reuse these settings. **Save defaults** sets the baseline for all profiles. Unsaved changes apply to this run only. The trash path stays with a specific storage device and folder.
6. Choose **Preview sync**. Expand an action, artist or album and check its paths. You can uncheck any proposed operation. Start with one album on a spare folder. Check the result on the player and preview a second time. Unchanged tracks should need no transfer.

The terminal has an interactive Sync command in menu option 3. For a comparison that cannot start a transfer, use the following command. You can append a saved profile name in quotes.

```sh
.venv/bin/python mixie.py --sync-preview "/path/to/Music"
```

## Featured artists in track titles

1. For an existing profile, select **Sync → Compatibility → Move featured artists to titles**. This works on any player. The H2 preset also selects it. Existing profiles keep their settings until you change them.
2. For joint credits, type the preferred name in **Lead artists**. Separate multiple names with semicolons. MIXIE also uses [saved library groups](LIBRARY_RETEST.md#group-an-artists-collaborations). A player preference changes only that profile.
3. To see one folder per artist, choose **Folders & files → Album artist → Album** and **Title** for the filename. Use **Update**, save the profile, then choose **Preview sync**. Check the proposed paths and tag changes. Try one album first. **Add only** leaves existing copies in place.

| Library credit | Lead artists setting | Player artist and album artist | Player title |
| --- | --- | --- | --- |
| Lead feat. Guest | Empty | Lead | Song (feat. Guest) |
| Guest x Lead | Lead | Lead | Song (feat. Guest) |
| Lead & Guest | Lead | Lead | Song (feat. Guest) |
| Simon & Garfunkel | Empty | Simon & Garfunkel | Song |

MIXIE recognizes explicit feat., ft. and featuring credits. For joint names, a separate album artist, a matching library artist folder or a guest already named in the title can identify the lead. Ambiguous names stay together. Compilations keep **Various Artists** as the album artist. A featured appearance on one song does not move a multi-track album to the guest's folder.

Sync verifies the exported tags and encoded audio. An existing managed copy can move and change tags in one confirmed update. MIXIE preserves conflicting files and removes only empty folders it created. Check for zero further transfers on a second preview. Turning the option off and syncing in **Update** restores the original credits on verified copies. The library and album backups stay unchanged.

For a read-only comparison you can also run `.venv/bin/python mixie.py --sync-preview "/path/to/Music" --featured-titles`. Include your saved profile name after the folder to use its lead artists.

## One folder per album

Select **Folders & files → Music + Cover Only** to put all discs together and name each track by title. For example, the folder `For One Night Only/` can contain `Authority.flac`, `Chaos Control.flac` and `cover.jpg`. MIXIE looks for front artwork in the album and disc folders, then checks embedded pictures. If there is no artwork it still copies the music. Booklets, cue sheets, lyrics and other extras stay in the library.

The preset selects **Update** and turns off trash cleanup. Player compatibility, device backup, discovery and free space settings stay as you set them. You can change any field before previewing. **Save profile** remembers the layout for this player. For tracks alone, clear **Compatibility → Include cover.jpg**.

- Two different albums with the same title get artist names in their folder names. If the artist is also the same, a short edition identifier distinguishes them. Repeated track names get a disc or track number when needed.
- MIXIE spells the compilation credit **Various Artists** consistently on exported copies. Individual performers keep their names. The first sync after upgrading may show **Update** for copies with all-caps credits. The library files stay untouched.
- A verified cover MIXIE created can move with its album. A custom image, an ambiguous old set of covers or an unrelated file stays where it is. Changing layouts never requests a blanket cleanup of the card.

To preview this layout from the terminal, substitute the mounted music folder. Add your saved profile name in quotes after the folder to include that player's compatibility settings.

```sh
.venv/bin/python mixie.py --sync-preview "/path/to/Music" --music-and-cover
```

## What each mode can do

| Mode | Behavior |
| --- | --- |
| Add only | Copy missing music. Leave existing files and their names alone. |
| Update | Also reorganize verified copies and refresh changed library files or compatibility settings. This is the default. |
| Mirror | Also propose permanent removal of unchanged tracks that MIXIE copied from this library and whose sources are now absent. |

Mirror checks the file contents again and requires confirmation. A missing, unreadable or empty library cannot authorize removals. Switching the library folder protects copies from the previous library. Selecting fewer albums never instructs Mirror to delete the others.

A changed device file stays in place unless you select and confirm a proposed replacement. A conflict stays untouched. For ambiguous copies with matching tags, MIXIE can compare their encoded audio packets. It also checks the packets when it changes artwork or disc tags. It does no audio fingerprinting or transcoding.

## Rename existing tracks

Choose **Update**, set the filename format to **Title**, and select **Preview sync**. Look for **Move** next to the tracks you want to rename. A move verifies the bytes before and after the rename. Changing artwork or playback settings at the same time may also require an **Update**.

MIXIE recognizes a unique saved path even if the card reports a different capitalization. When two files match that spelling, it leaves both in place and reports a conflict. Renaming a file you put on the card yourself gives Mirror no permission to remove it later.

## Level playback on the H2

1. Select the music folder and the H2 profile. Under **Compatibility**, choose **Use H2 settings**. To keep your existing artwork preferences, just enable **Track ReplayGain**. Choose **Save profile**.
2. Use **Update** and preview one album first. Existing copies may need a one-time refresh. **Add only** leaves those copies alone.
3. On Rockbox, select **Track Gain** in the ReplayGain playback settings, enable **Prevent Clipping** and start with **Pre-amp** at **0 dB**. Compare a quiet track and a loud one at the same volume setting.

MIXIE measures each selected track locally with FFmpeg. It writes `REPLAYGAIN_TRACK_GAIN` and `REPLAYGAIN_TRACK_PEAK` to the exported copy and checks the saved tags and audio. The player applies the adjustment during playback. The library and its album ZIPs stay unchanged. A player that ignores these tags will sound the same as before.

The target is −18 LUFS with a ceiling of −1 dB true peak. A quiet song with a loud peak can stay quieter to avoid clipping. The first pass reads the full audio and can take a while. MIXIE saves the measurements in `.mixie-sync/loudness.json` by file checksum so a second player can reuse them. To export the library's own tags again, clear **Track ReplayGain** and preview **Update**.

## Resolve a warning

A matching `cover.jpg` is reused when its bytes match the JPEG MIXIE would export. An unfamiliar, different cover stays in place. For a spelling change such as Motley Crue to Mötley Crüe, MIXIE checks the album and saved checksums for both copies before proposing a move. It removes only empty folders it created and still recognizes. The report lists preserved conflicts separately from failed transfers.

## Keep music off a device

Uncheck a row to skip it once. Use **Always exclude** to remember an artist, album or track. A complete album you remove from the device stays off future automatic selections. Check a track to include it once, or use **Edit exclusions** to restore automatic selection. **Save inventory** saves these choices when no transfer is needed. An interrupted new album remains eligible for retry.

## New music on the device

**Copy to Inbox** selects new device tracks for copying. **Ask** leaves them unchecked for you to select. **Ignore** skips discovery. MIXIE checks for identical copies waiting in Inbox and staging. A single, bonus track and different edition can remain separate even when the title matches. A possible lossless upgrade to an MP3 goes to Inbox for evaluation. A file extension alone cannot establish quality.

After a successful transfer, MIXIE offers to ingest just the verified discoveries. Decline to leave them in Inbox. The device originals stay in place. This handoff preserves previous review decisions. Starting a regular Auto-Ingest later still rebuilds the review queue from Inbox and staging.

## Choose how to scan

Save a verification level in the device profile or select it for one run. MIXIE walks both folders on every preview. The local Sync inventory holds tag summaries and file identifiers, with no audio or picture data.

| Scan | When to use it | What MIXIE reads |
| --- | --- | --- |
| Quick | Frequent transfers on a trusted device | Reuse unchanged library and device tags. Read new and changed files. |
| Standard | Default for regular use | Reuse unchanged library tags and read device tags and picture metadata again. |
| Deep | Suspected damage or changes made by another app | Read tags and hash the music on both sides, including files whose reported timestamps did not change. |

Reusing tags requires a matching storage and library identity, path, file revision and summary checksum. Quick can miss an edit if a filesystem reports exactly the same revision. Standard can miss a change to audio alone if both file information and tags stay identical. Choose Deep after an unexpected shutdown or if a player reports unreliable timestamps.

For a preview from the terminal, run `.venv/bin/python mixie.py --sync-preview "/path/to/Music" --verification deep`. To use a profile, insert its name after the path.

## Storage, verification and recovery

- **Preview** changes no music, Inbox files, inventory or trash. It estimates space before transfer. Converted artwork and filesystem allocation can change the final size. MIXIE checks available space again while writing. Reduce the selection if the reserve would be breached.
- Every new transfer is flushed and read back before publication. Moving, replacing or removing a managed track requires a fresh checksum of the device file. A changed track is left for a decision.
- **Trash folder** is optional. Pick a dedicated folder such as `.trash` on the same storage. Enabling cleanup adds its entire contents to the preview, including non-music files. Permanent removal requires confirmation. MIXIE leaves the trash directory itself in place. Links, protected system folders and nested mounts block unsafe operations.
- **Pause** stops at a safe point. **Cancel** offers stopping now or after the current album. After a disconnect, reconnect and use a fresh preview. Recheck any conflict before replacing a file. Successfully verified transfers can be reused. **Eject** unmounts just the selected partition where supported.
- MIXIE keeps profiles and one current inventory per destination under `.mixie-sync/` in the installation. A filesystem UUID helps identify the same card in another reader. Without a stable identifier, reconnecting can require selecting the folder again. **Workstation** controls device detection and whether busy requests queue a fresh preview. Connections and queued requests never authorize transfers.

## Back up and restore a player

Device backup is optional. Leave it **Disabled** on devices where you only want music transfers. Each card has its own setting. A backup contains ordinary files, including settings and playlists. It cannot recreate partitions, a bootloader or a damaged filesystem.

1. Choose the player's music folder in **Sync**. In **Device backup**, select **Manual** for **Back up now**, or **Automatic** to verify a backup before Sync writes anything.
2. Choose the **Card folder to back up**. For a player with `Music/` and `.rockbox/` at the top level, choose the card root. This explicitly expands the backup scope beyond the music folder. The music comparison still uses the chosen music folder.
3. Leave **Only include** empty to cover all eligible files. To limit the backup, enter one relative path per line, for example `.rockbox` and `Playlists`. **Exclude** takes precedence. Check the selection for private files. The ZIPs are unencrypted. MIXIE skips recognized audio, generated music covers, trash, temporary files and protected system folders. Links and nested mounts in the selection stop the backup.
4. Choose how many versions to keep, then **Save profile**. MIXIE stores verified ZIPs in `.backups/Devices/` on the computer. The default is two versions. Identical contents reuse the latest ZIP. If more than a quarter of previously saved filenames disappear, MIXIE stops before rotating backups or starting an automatic transfer. Check the card and filters before retrying.

To recover a card, choose the saved ZIP and **Restore folder**. For a blank replacement card, select its mounted root. Choose **Verify and preview restore**, then check the files to restore. New files start selected. Existing files require explicit replacement approval. **Restore selected** verifies the copied bytes and leaves unrelated files alone. Create or select the music folder on that card and preview Sync separately to put music back.

## Compatibility and testing

The current music formats are FLAC, MP3, WAV and AIFF. A phone must expose a mounted directory supporting space queries, safe renames and read-back. A Dolphin `mtp:/` address alone is insufficient. Playlist selection is planned separately.

Run the isolated Sync tests with generated music and disposable folders.

```sh
.venv/bin/python -I -B tests/run_isolated.py test_sync test_sync_desktop test_sync_upgrade test_device_backup
```

Before merging, test the actual player with a backed-up card. Check JPEG display, switching readers, disconnecting during a test copy, reconnecting, free space and ejection. Test phone storage independently.
