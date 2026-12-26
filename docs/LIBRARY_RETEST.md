# Retest the Music Library

## Check for changes offline

Open **Workstation → Quick library check…**. Close the results to finish without starting Auto-Ingest. You can run this check with pending work in Inbox, staging or Review. It leaves that work alone.

MIXIE reads the music and artwork once, then checks the ZIP checksum for albums with a matching import snapshot. **Unchanged** means the files match the saved album inventory, the complete ZIP matches its verified checksum and every audio file has a matching import destination. The check skips copying, decoding, fingerprinting and online lookups. Its duration depends on how quickly the drives can read the files.

| Result | What to check |
| --- | --- |
| Library files changed | A filename or file contents differ from the saved album inventory. A new cover can trigger this. |
| Check extra tracks | The folder and backup match, but some audio files lack a direct import mapping. **Copy results** lists them. An older duplicate can still be present in the live folder. |
| Missing ZIP, ZIP or receipt differs, No import receipt | MIXIE could not confirm the current backup against a matching import. Inspect your library and backups before deciding which copy to keep. |
| Backup only | A ZIP remains without a corresponding live album containing audio. Check for a rename or a missing album. |
| Loose track, Unsupported audio | The track is outside an artist/album folder or the folder contains no supported audio. |

The check compares current files against earlier verification. It does not test new matching rules, make cleanup decisions or mark reviews complete.

## Keep one artist folder

MIXIE keeps folder names separate from album and performer credits. A single MusicBrainz album artist can reuse a previous folder when an earlier import with that artist ID still verifies. On a library retest, MIXIE can also recognize the original album through its source files and staging transaction. Conflicting IDs or several possible folders stop automatic filing. A similar name alone is insufficient.

### Group an artist's collaborations

New imports with an explicit feature such as `Lead feat. Guest` use the lead artist's folder. The full performer credit stays on the song. MIXIE keeps joint names like `Earth, Wind & Fire` together by default.

To collect a particular artist's joint credits under one folder, close MIXIE and run the preview from the launcher folder. Replace the example names with the folder names you want to use.

```sh
.venv/bin/python src/mixie_retest.py --artist-folders --group "Lead" "Another Artist"
```

The preview lists the affected albums and checks their backups offline. Check the proposed moves, especially for band names containing commas, `&`, `x` or `and`. If the destinations look right, apply the same selection.

```sh
.venv/bin/python src/mixie_retest.py --artist-folders --group "Lead" "Another Artist" --apply
```

This saves the choices for this library, including future imports. For example, `Lead & Guest`, `Guest x Lead` and `Guest, Lead, Third` all file under `Lead`. Matching uses whole names and ignores case. If several chosen artists share a credit, the first matching performer in the credit gets the album. A track guest on a multi-song album does not move the album. The command looks at artist folders, so a word in an album or track title alone never selects music to move.

MIXIE moves whole albums with their artwork, verifies the ZIPs in the new location, and retains prior ZIPs for recovery. It preserves the audio, tags and existing import receipts. Two copies with the same destination must have identical files, including artwork. If they differ, the check stops before moving either copy. After an interruption, repeat the apply command to resume. This operation needs no full library retest.

### Correct an existing compilation folder

New compilations use `Various Artists`. If the old spelling already exists, MIXIE keeps using it until you run the offline repair. Close MIXIE and preview the changes from the launcher folder.

```sh
.venv/bin/python src/mixie_retest.py --artist-folders
```

The preview lists affected albums, including any identical copies. If a backup differs, the message names the ZIP and shows files found on only one side or changed under the same name. Check the list, then apply it.

```sh
.venv/bin/python src/mixie_retest.py --artist-folders --apply
```

Without `--group`, the command checks compilation capitalization, established spellings, explicit featured credits and saved collaboration preferences. Case-only changes require a case-sensitive drive. The repair checks only affected albums, keeps the original ZIPs in `.backups/Retained/`, verifies current ZIPs under `.backups/Library/`, and preserves the original import records. A duplicate album can be consolidated only when every filename and checksum matches, including artwork and extras. Different files or editions stop the repair. Audio files and tags stay unchanged.

The ZIP under the original artist spelling must match the live folder exactly. A ZIP under the new spelling might come from an earlier filename format, such as `01 - Title.flac` instead of `Title.flac`. MIXIE accepts renamed tracks only when each file matches one recording on the other side. It checks file hashes first, then all encoded audio frames for retagged FLAC or MP3 tracks. Artwork, extras and files with unchanged names must match exactly. MIXIE keeps the earlier destination ZIP intact in `.backups/Retained/` and verifies it before publishing the current ZIP.

If interrupted, resolve any reported disk or permission problem and repeat the apply command before importing more music. Quick library check can verify the result without a retest.

### Remember an artist's other name

Use the alternate credit first and the exact folder name to keep second. Replace both example names. An alias changes where MIXIE files music. It leaves artist and album artist tags intact.

**If both folders exist**, close MIXIE and preview this pair with `--merge`. Review the listed albums, then add `--apply` to consolidate them and remember the alias.

```sh
.venv/bin/python src/mixie_retest.py --artist-alias "Other credit" "Folder to keep" --merge
.venv/bin/python src/mixie_retest.py --artist-alias "Other credit" "Folder to keep" --merge --apply
```

MIXIE checks the source albums and the destination for conflicts before moving music. It consolidates byte-identical copies, including artwork and extras. A different album with the same folder name blocks the merge and leaves both copies in place. MIXIE verifies the current ZIPs, retains the old ZIPs for recovery and saves the alias after the move. If interrupted, repeat the same merge command with `--apply`. This works offline and only processes the two named artists.

**If only the destination exists**, save the alias without a merge.

```sh
.venv/bin/python src/mixie_retest.py --artist-alias "Other credit" "Folder to keep"
.venv/bin/python src/mixie_retest.py --artist-alias "Other credit" "Folder to keep" --apply
```

The first command previews the choice. The second saves it for this Music Library. Neither moves existing files. Keep `.mixie_state/artist-folders/` with the installation so old import records can follow repaired paths.

## Remove a confirmed extra track offline

If an earlier ingest grouped two copies but both are still in the library, close MIXIE and preview the affected album from the launcher folder. Replace `Artist/Album` with its folder names under Music Library.

```sh
.venv/bin/python src/mixie_retest.py --library-copies 'Artist/Album'
```

The preview lists the files MIXIE would remove and keep. To apply the verified changes, run the same command with `--apply`.

```sh
.venv/bin/python src/mixie_retest.py --library-copies 'Artist/Album' --apply
```

This checks one album offline. MIXIE needs a saved import that grouped the extra file under the surviving track. It checks both recordings again, verifies the new album ZIP and preserves the old ZIP under `.backups/Retained/` before removing the extra file. If interrupted, rerun the command. If MIXIE cannot confirm a copy, leave the files in place and retest just that album.

## Retest just a few albums

1. Use the filter in **Quick library check** to find albums by artist, title or status. Check the albums you want to rescan. Filtering keeps earlier selections.
2. Finish pending work and empty Inbox and staging before starting. Type **RESET FOR RETEST** and click **Retest selected**. MIXIE rechecks the chosen files and stops if they changed after the check.
3. MIXIE verifies the selected album ZIPs and copies the complete albums, including discs, covers and extras. Normal Auto-Ingest then checks those copies with current matching rules. The original library stays in place. Normal imports can still update library files.

**Workstation → Library retest results** shows the most recent retest. A selected retest reports only its own inputs. If an import destination is missing, this report leaves the issue open instead of searching every unselected album for a matching file.

## Retest everything

Retest sends a fresh copy of the finished library through Auto-Ingest. The live library stays in place, so MIXIE can reuse existing recordings. Normal ingest and review decisions can still update the library.

### Before starting

Finish outstanding reviews and clear pending work through MIXIE. Retest requires an empty Inbox and no staged files. It checks the space needed for the Inbox and staging copies, then verifies the album ZIPs in [Backup Library](BACKUPS.md). There is no extra recovery image or parked copy of the library.

### Run a retest

1. Choose **Workstation → Retest Music Library…**. Check the library path, file count, and Inbox destination.
2. Type **RESET FOR RETEST** and choose **Back up & start retest**. MIXIE checks the Inbox copy against the library before starting Auto-Ingest.
3. Open **Workstation → Library retest results** to see the results again. Ordinary Auto-Ingest runs do not repeat the retest summary.

A track marked **Outside current library** has an old destination and no unique matching file in the selected library. MIXIE checks exact file hashes within the current library. A filename match alone cannot establish a successful import. **Unaccounted** means the report could not connect a retest input to an import or a review.

## Terminal commands

Run these from the folder containing the launcher.

| Operation | Command |
| --- | --- |
| Check for changes offline | `.venv/bin/python src/mixie_retest.py --check-library` |
| Preview the full retest using names and sizes | `.venv/bin/python src/mixie_retest.py --preview-full-library` |
| Verify backups and prepare Inbox | `.venv/bin/python src/mixie_retest.py --prepare-full-library 'RESET FOR RETEST'` |
| Start ingest | `.venv/bin/python mixie.py --auto-ingest` |
| Read results | `.venv/bin/python src/mixie_retest.py --retest-results` |

**Restore legacy retest** is for older installations that parked their previous work. Resolve any outstanding legacy restore before starting another retest or retiring previous backups.

## Clear finished albums from an earlier run

Close MIXIE and run the preview from the folder containing the launcher.

```sh
.venv/bin/python mixie.py --cleanup-albums
```

Each **Would clear** line identifies an album folder in a shared delivery. To remove those verified copies from Inbox and staging, run the following command.

```sh
.venv/bin/python mixie.py --cleanup-albums --apply
```

A **Kept** line names one example from a group of albums linked by downloads. Zero eligible album folders means this check found no independent album subfolders to remove. To inspect the saved downloads and parked album copies separately, use [Preview staging](BACKUPS.md#inspect-saved-staging-copies) or `--compact-staging`. Neither preview requires a library retest.

Both commands run offline. Applying cleanup repeats the checks against the current files, the Music Library and the album ZIPs. It also removes matching working copies that earlier runs kept under `.staging-provenance/`. The review queue, library files and backup ZIPs stay in place. Repeat the apply command to resume an interrupted cleanup.

MIXIE keeps a folder if unresolved music shares its files or if it cannot verify ownership. A shared ZIP stays intact until the last album verifies.

## Reading a result

New retests copy sibling albums into separate Inbox folders when an artist folder contains only album directories. This lets MIXIE finish one album while another stays in Review. Each album keeps its disc folders and extras. The results use the original library paths. Older sessions and mixed folders keep their original layout.

To retry the remaining albums, run **Auto-Ingest** with the pending files still in place. Move any diagnostic ZIPs out of the Inbox first. A fresh scan replaces the current review queue.

An old absolute destination can stop matching after the library moves. MIXIE can verify a moved output by a unique checksum from its receipt. It never opens the old path outside the configured library.

**Present without receipt** means the retest input has a single exact copy in the current library, but MIXIE has no import mapping for it. **Ambiguous destination** means more than one file could explain the match. Neither status counts as an import. A track that has no mapping or matching bytes stays **Unaccounted**. A matching title alone is insufficient.
