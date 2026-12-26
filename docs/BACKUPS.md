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

## Read the storage overview

**Workstation → Settings → Storage and recovery** shows file sizes. Only the matching preview can tell you what MIXIE could remove. The entries below were previously grouped with older backups or omitted.

| Entry | Location | What it holds |
| --- | --- | --- |
| Library snapshots | `.mixie_state/archive-v2/library-snapshots/` | Earlier full-library images. A single import receipt can still require an entire ZIP. |
| Source snapshots | `.mixie_state/archive-v2/source-snapshots/` | Copies of earlier downloads and their inventories. |
| Archive rollback | `.mixie_state/archive-v2/v1-rollback/` | Files preserved when the backup layout changed. |
| Retest sessions | `.mixie-retest-sessions/` | Retest inventories and, for some older runs, the previous library, Inbox or staging folders. |
| Other app state | Remaining files in `.mixie_state/` | Settings, review decisions, import history and other internal files. Staging records and earlier singles appear separately. |

Keep these folders intact. **Preview staging** leaves this history in place. **Preview migration** checks history separately and lists protected library snapshots first. If an earlier retest supplied music, MIXIE can show why its receipts still need that snapshot. The staging preview reuses any library check it already performed for this explanation. A completed receipt that can use the current backups still needs a separate migration. Other receipts or missing recordings can keep the same snapshot protected.

## Inspect saved staging copies

An empty Inbox or album list can coexist with saved downloads. A **saved source** is a copy of a delivery used to build albums. A **parked album** is an organized working copy kept after verification while other music from the same delivery waits for review. Either can be the only surviving copy of a file.

Open **Workstation → Settings → Storage and recovery**. Check the paths and totals, then choose **Preview staging**. With the desktop closed you can run the same check from the project folder.

```bash
.venv/bin/python -B mixie.py --compact-staging
```

The preview works offline. For saved sources it can read the whole library and the current album ZIPs. It does not run Auto-Ingest, change tags or copy the collection. **Eligible** counts file sizes. Shared disk blocks can reduce the actual space reclaimed.

| Preview result | How to interpret it |
| --- | --- |
| Interrupted album | MIXIE checks files left behind while assembling an album. The report shows the folder, size, file count and how many files match the library and its ZIPs exactly. |
| Parked album | MIXIE checks the finished album and its backup, then checks every working file against its original source. The verified working copy can be replaced with a small receipt. A shared source may still be needed. |
| Independent source or fully verified group | The Inbox copy is absent. MIXIE checks ownership, outstanding work and coverage in the library and ZIPs. Retagged FLAC and MP3 files can match by encoded audio. The default preview requires an exact backed-up copy of artwork, booklets and other files. |
| Kept | Leave the files in place. Check the reason before taking action. A single unresolved file can protect a whole delivery. |
| Records only | Consolidation can reduce the number of files even when no music is eligible. |

If you changed the Inbox location, leave the new setting in place. MIXIE can check an older receipt from the original default `Inbox/` if it still matches the saved delivery and that name is absent from both Inboxes. A new download of the same name blocks cleanup of the affected source. No Inbox files are moved.

### Keep unmatched extras

Choose **Preview staging with extras** or run this offline preview.

```bash
.venv/bin/python -B mixie.py --compact-staging --keep-extras
```

If every recording has verified coverage, MIXIE can preserve unmatched artwork, cue sheets, booklets and notes under `.backups/Recovery/Extras/`, grouped by delivery with the original relative filenames. The preview shows the extra bytes to copy and the estimated net reduction. It writes no extras. An unmatched song, unknown file or conflicting recovery copy keeps the source in place.

Only after separate approval does MIXIE save the extras and verify their checksums before removing the corresponding working copies. It makes no new album ZIPs. An interrupted run can reuse identical extras after a fresh preview. The two staging previews have separate confirmation tokens.

### Interrupted work and confirmation

An interrupted album can be incomplete. MIXIE checks every file, including artwork. A retagged FLAC or MP3 needs both identical encoded audio in the backed-up library and a byte-for-byte original in a saved source that will survive this cleanup. Other files need an exact match in the library and its current ZIPs. If MIXIE cannot account for a file or encounters an unfamiliar pending operation, it still reports the other verified copies but disables staging cleanup and record conversion. Keep the whole folder in place. Active repair journals and unsafe paths can still stop the check.

**Clean staging** removes the listed working copies after confirmation, including any old tags unique to them. **Consolidate records** appears when only records can change. The terminal prints a separate command with a token for the exact preview. Applying repeats the checks. After changes or an interruption, preview again. Preserve any recovery directories if MIXIE reports unfinished work.

Before adopting the new format, keep an independent copy of any original downloads or pre-upgrade state you need for rollback. Older releases cannot read the database. MIXIE verifies each converted staging record before removing its JSON file. It leaves unrelated settings, review data, journals and unrecognized files alone. Never delete `.staging-provenance/` manually.

**Preview migration** checks older backup and retest files separately. Its unmatched count is the number of distinct files whose recordings MIXIE could not verify in the backed-up library. Several versions can belong to one song. The staging action leaves those older backups in place.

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
