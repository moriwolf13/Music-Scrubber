# MIXIE

MIXIE organizes a local music library on Linux. Drop in a folder of downloads, loose tracks, or ZIP files. MIXIE checks the recordings and album editions, tags the library copies, and brings uncertain matches to you for review.

## Install and launch

Install Python 3 with `venv` and FFmpeg. Place the Chromaprint `fpcalc` executable in `.tools/` inside the repository. For online identification, set `ACOUSTID_CLIENT_KEY` or save your key in `~/.config/mixie/acoustid_key` with permissions `0600`.

Install the Python dependencies from the repository root.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r .requirements.txt
```

Open the desktop app with `.venv/bin/python mixie.py --gui` or the terminal menu with `.venv/bin/python mixie.py`.

## Import music

1. Open **Workstation → Settings** to choose your Inbox and Music Library. By default, `Inbox/` is inside the repository and `Music Library/` is next to it. Settings also lets you choose a release region, clean or explicit edits, and a track filename format. New tracks use **Title** by default.
2. Put your downloads in the Inbox. In **Auto-Ingest**, select **Scan inbox & staging**. The track list shows what MIXIE is scanning and which albums need a decision. **View transcript** opens the run log.
3. Open **Review** for any albums that need attention. A new Auto-Ingest rebuilds this list from the current Inbox and staging folders, so apply any review decisions you want to keep before starting another scan.

For a standalone track with a blank, `Unknown`, or `Unknown Album` tag, MIXIE checks for a matching release first. If the search finds none, MIXIE uses `Track Name (Single)` for the album tag and Library folder. The track title stays separate. Numbering such as `3/12` keeps a song from being mistaken for a standalone single.

MIXIE files explicit `feat.`, `ft.` and `featuring` credits under the lead artist. The track keeps its full performer credit. You can [group a chosen artist's collaborations](docs/LIBRARY_RETEST.md#group-an-artists-collaborations) across existing folders, current backups and future imports, even when the artist appears second.

If AcoustID or MusicBrainz drops out, MIXIE finishes the other albums and retries the interrupted checks once. Albums still waiting for a service stay in staging. You can see them in **Review → Awaiting provider** and try again with the next scan.

Loose songs placed directly in Inbox can share the `Unsorted` staging folder. When MIXIE can trace each song to a separate file, it clears verified downloads and their staging copies after checking the Library files and ZIPs. Songs still waiting for review or a provider stay put. To finish an earlier batch offline, open **Workstation → Finish verified backups and cleanup**. This checks all pending verified imports without starting a new scan.

To stage downloads offline, run `.venv/bin/python mixie.py --stage-only`. To see which albums are waiting for review or verification, run `.venv/bin/python mixie.py --queue-status`.

## Review an album

- MIXIE groups matching regional editions and shows the preferred region first. **Show all** expands the list if you need a specific pressing. In the terminal, type `all`.
- To use a particular edition, select **Choose release**, pick a release or paste its MusicBrainz release URL, then select **Use release tags**. Check the album fields, cover, and track order.
- For a flagged recording, select the recording you want and press **Use choice**. MIXIE advances to the next flagged track.
- To finish one album, select **Apply this album**, then **Confirm?**. To finish several together, choose **Mark reviewed & next** for each one. Open the **Apply All queue**, select **Apply All**, and confirm the batch.

After import, MIXIE verifies one compressed ZIP of the finished album. Downloads are never archived. Use **Workstation → Backup Library** to check the whole collection.

When an artist folder contains several albums, MIXIE can clear each verified album folder from Inbox and staging while its siblings stay in Review. It keeps a shared ZIP or a folder of mixed tracks intact until all its music is accounted for. If a backup or cleanup was interrupted, open **Workstation → Finish verified backups and cleanup**.

For albums left by earlier runs, [preview and clear verified folders offline](docs/LIBRARY_RETEST.md#clear-finished-albums-from-an-earlier-run) without starting a new scan.

If staging looks empty but still takes up space, open **Workstation → Settings → Storage and recovery → Preview staging**. This checks saved sources, parked albums and staging records without starting an import. If a booklet or cue sheet holds an entire download, **Preview staging with extras** shows how much space you could save while preserving those files. Read [how staging cleanup works](docs/BACKUPS.md#inspect-saved-staging-copies) before making changes. Older releases cannot read the new staging database.

The [storage overview](docs/BACKUPS.md#read-the-storage-overview) lists previous library snapshots, archived sources and retest sessions separately. After checking the library, use **Workstation → Settings → Storage and recovery → Preview migration**. You can recover missing music without deleting anything. Read the [backup guide](docs/BACKUPS.md) before retiring history.

## Sync a player

Open **Sync** and choose a mounted music folder. **Folders & files → Music + Cover Only** puts the tracks from each album together with one `cover.jpg` when artwork is available. You can also choose your own layout. **Compatibility → Use H2 settings** enables JPEG covers, Track ReplayGain, single-disc tag removal and featured artists in titles on the player copies.

To group collaborations on any player, enable **Compatibility → Move featured artists to titles**. For joint credits, **Lead artists** lets you choose the main artist. Preview the paths and tags before updating. [How guest credits work](docs/SYNC.md#featured-artists-in-track-titles)

Choose **Preview sync** to compare tracks without changing either collection. Expand the list to select individual albums or tracks. **Device backup** can save Rockbox settings and playlists separately. It starts disabled for each card. The [Sync guide](docs/SYNC.md) covers profiles, copying new music into Inbox and the rules for removing files.

For a read-only comparison from the terminal, replace the path with your destination.

```sh
.venv/bin/python mixie.py --sync-preview "/path/to/Music"
```

## Find a past run

After closing MIXIE, look in `.mixie_logs/gui-runs/`. The two latest Sync runs and two latest backup migration reports are kept separately from the scan transcripts. Sync reports show the selected and skipped actions, old and new paths for moves, and any failures. Migration reports include reasons for keeping older files. Previewing a Sync alone leaves no report.

## Guides

- [How MIXIE matches, tags, and archives albums](docs/ARCHITECTURE.md)
- [Back up the library and retire older snapshots](docs/BACKUPS.md)
- [Check the library offline or retest selected albums](docs/LIBRARY_RETEST.md)
- [Run the tests and find the relevant code](docs/DEVELOPMENT.md)
