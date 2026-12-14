# Back up the Music Library

Choose **Workstation → Backup Library** or run `.venv/bin/python mixie.py --backup-library` from the MIXIE folder. Auto-Ingest and Review use the same writer for the albums they finish.

## Where the music goes

| Music Library | ZIP under the MIXIE folder | Inside the ZIP |
| --- | --- | --- |
| `Artist/Album/Disc 1/Song.flac` | `.backups/Library/Artist/Album.zip` | `Disc 1/Song.flac` |
| `Artist/Album/cover.jpg` | `.backups/Library/Artist/Album.zip` | `cover.jpg` |
| `Artist/notes.txt` | `.backups/Library/.mixie-loose/Library files.zip` | `Artist/notes.txt` |

The full backup includes files at the library root and artist level in the loose files ZIP. To restore an album manually, extract it into the matching empty artist/album folder. Leave out `mixie-archive-manifest.json`, which lists the SHA-256 checksums. Extract loose files relative to the library root.

MIXIE uses lossless ZIP Deflate at level 9. Already compressed FLAC and MP3 files may shrink very little. MIXIE reuses unchanged, verified ZIPs. The first run after upgrading can take a while as it recompresses older uncompressed ZIPs.

Music backups contain the finished library. Optional [device backups](SYNC.md#back-up-and-restore-a-player) keep settings and other non-music files separately in `.backups/Devices/`. MIXIE keeps receipts and checksums to finish interrupted work. It makes no new download archives, staging snapshots, full-library images or parked copies during retests. The Inbox and staging can still contain work in progress.

## When a backup changes

MIXIE works one album at a time. It checks free space for a temporary ZIP next to the destination, including at least 64 MiB of headroom. It rereads the ZIP and compares every member against the library before replacing the previous copy. A failed write leaves the old backup in place.

If a filename changed, MIXIE checks the SHA-256 of the old member against new names in the same album. Each new file can account for one old file. A byte-for-byte match lets MIXIE use the new name without keeping a second ZIP.

For a renamed FLAC or MP3 with changed tags, MIXIE compares the encoded frames. It also checks FLAC stream information. An MP3 with an unknown trailer or an incomplete frame needs a whole-file match. Each new file can still account for only one previous name.

When an old name disappears without a verified match, MIXIE prints the unmatched name and moves the existing ZIP to `.backups/Retained/Artist/` after verifying its replacement. The current ZIP in `.backups/Library/` contains exactly the files in the live album. A track that was renamed and retagged can end up here even if the recording sounds the same. An unresolved recording keeps the whole ZIP out of cleanup.

A standalone single can have a receipt from a previous import. When a verified album recording takes its place, MIXIE checks both library ZIPs and saves a small ownership receipt. It no longer parks loose audio files in hidden application state. A ZIP that still proves an older import can remain in the backup folder.

## When a whole album goes missing

The first successful **Backup Library** run records which albums were present. Later full runs compare the same Music Library folder and filesystem. A unique one-to-one move of the same files can reuse the new location and retire the old ZIP once its replacement verifies. Normal ingestion, review and retest never run the missing-album cleanup.

In **Settings → Missing album backups**, choose how to handle later removals.

| Setting | Result |
| --- | --- |
| Ask (default) | Show the missing albums together. Restore from the ZIPs, keep them, remove them permanently or cancel to decide later. |
| Retain | Keep missing albums backed up without a prompt. |
| Remove | Automatically remove eligible ZIPs when the artist directories are intact, some albums still match and at most one quarter of the previous album list disappeared. Larger changes prompt for a decision. |

MIXIE keeps unrecognized ZIPs and those needed by import receipts. A change of library location starts a new comparison baseline. In the terminal, use the token printed by Backup Library with the chosen action, for example `--resolve-backups TOKEN restore`. Restoration checks every member and refuses to overwrite an existing folder.

If an album ZIP is corrupt or unrecognized, MIXIE leaves it in place, finishes checking other albums and reports an incomplete backup. Resolve any reported failures before proceeding to cleanup.

## Reclaim space from older versions

Finish any pending import cleanup. If you need to restore an earlier retest, do that first. Once you retire part of a parked retest, you cannot roll back that session.

1. Run **Workstation → Backup Library**. Resolve any failures. Check that the library path is the one you want.
2. Under **Workstation → Settings → Storage and recovery**, choose **Preview migration**. The scan reads the live music and current ZIPs, then checks older backups and parked retest files. A large collection may take a while. The preview changes no music.
3. Filter the unmatched recordings and check only the ones you want. **Recover selected** copies them to a new `Recovered-…` drop in Inbox and verifies the copies. It leaves the old files in place. Identical files appear once. Different versions can appear under the same title, so check the path, size and checksum.
4. Run Auto-Ingest, finish any review, run Backup Library again and preview migration again. An Inbox copy alone never counts as backup coverage.
5. Check the size and the listed retests. **Retire verified history** permanently removes the eligible copies after confirmation. This discards old tags, covers, booklets and original containers in those copies. MIXIE checks the plan again and stops if it has changed.

Cleanup needs a whole-file SHA-256 match or verified identical FLAC or MP3 audio in the backed-up library. A similar title or fingerprint is insufficient. An unmatched recording protects its archive. Receipts that still depend on older files can also keep them in place. The space estimate counts file bytes. Actual free space can differ. Do not delete entire state or retest folders.

### Terminal

Close the desktop app first. The preview prints a confirmation token and the commands for that inventory. Use the printed recovery command with comma-separated row numbers to copy recordings, or the separate finish command for permanent cleanup. Run a fresh preview after an interruption.

```bash
.venv/bin/python mixie.py --backup-library &&
.venv/bin/python mixie.py --migrate-backups
```

The earlier `--retire-backups` command still previews old backup files without examining individual files in parked retest folders.
