# How MIXIE handles an album

## Inbox and staging

Auto-Ingest scans the current Inbox and `.staging/`. It rebuilds the review queue at the start of each scan. Import receipts let MIXIE verify earlier work and finish an interrupted backup or cleanup.

New installations keep working audio under `.staging/`. Internal source copies in `.staging/.mixie-work/` are excluded from album discovery. The staging index and new delivery receipts share `.mixie_state/ingest/staging.sqlite3`. Other application records keep their existing formats. A verified album waiting on a shared delivery needs only a database entry once every file can be rebuilt from the source. A unique prior encoding needed for recovery belongs under `.backups/Recovery/`.

The storage layer in `src/ingest/records.py` uses an existing `.staging-provenance/` until its media and outstanding work are resolved. During explicit conversion, legacy JSON remains authoritative until the database transaction commits and a separate connection reads back the same content. The registry can move out of the legacy directory once only recognized control files remain. Ambiguous installations with two staging registries stop for inspection. See [staging cleanup](BACKUPS.md#inspect-saved-staging-copies).

A fresh checkout stages downloads in their original folder layout. Installations with album-folder staging enabled read local tags with Mutagen and group matching tracks under `Artist - Album`. Capitalization differences can match, and a missing album tag can take its provisional name from the source folder. The staging records keep track of which downloads supplied each file.

## Recordings and editions

MIXIE fingerprints tracks with Chromaprint, looks up recordings through AcoustID, and compares the album against MusicBrainz tracklists. A compatible release maps each supplied track to a distinct disc and track position. Among otherwise compatible editions, MIXIE prefers the selected region and falls back to worldwide releases. The defaults are US and explicit.

MIXIE looks for the named album among the releases shared by every file. It ignores differences in case and punctuation, understands variations such as “Volume Two” and “Vol. 2”, and allows one small typo in a word of six or more letters. Numbers and version labels keep their meaning. Artist names never get the typo allowance.

When several official releases nominate the same recordings, MIXIE checks the preferred region first. A complete tracklist must independently confirm the supplied single-disc order and titles before MIXIE skips repeated lookups. If the order is missing or the releases suggest different track counts, disc layouts or edits, MIXIE checks them separately. Only the editions actually checked can appear as evidence.

The recording matcher fills the positions in a unique order using recording IDs and timing. The printed lengths must fit within one second, and at least two thirds of the tracks must pass the general recording check. A remaining track can qualify only if its sole problem is a general duration discrepancy of at most ten seconds.

When a pressing remains uncertain, the [supplied sequence check](../src/ingest/source_sequence.py) can keep a fully numbered album in its existing order. It compares the disc layout, credits, titles, versions and timing against an official tracklist. For a concert packaged with a video, it can compare the complete CD portion separately. Missing hits require stronger evidence across the rest of the album. The scan reports how many tracks relied on timing. This path leaves recording and pressing IDs unassigned. Duplicate detection keeps its own timing rules.

MIXIE keeps a supported local title. When the verified recording and printed title agree, it can correct a typo or restore a truncated title. If one pressing omits a featured artist or explicit label, the exact recording sequence must account for the omission. Conflicting clean and explicit labels stay separate. MIXIE can use the resulting track order without assigning a specific pressing.

Review groups equivalent tracklists by recording, disc, position, timing, credit and version. For a long list with a complete named match, it also hides unrelated albums that account for fewer than half the files. **Show all** restores every suggestion. Selecting a specific release still uses its exact MusicBrainz ID.

Auto-Ingest can run local decoder and fingerprint checks on two tracks at once. It consumes results in album order and rechecks each file revision before using the result. Catalog requests keep their normal pacing. Grouping and writes remain sequential.

During fingerprinting, two files can land at the same album position even if an apostrophe or the playback level differs. Auto-Ingest compares the audio for those collisions before counting tracks for the edition search. It keeps the higher quality copy and prefers complete disc tags when quality ties. A different ending, a separate disc position or a marked remaster can keep tracks apart. Staging by itself still reads tags only.

If exact comparison cannot confirm a copy, the [waveform check](../src/media/copies.py) requires a matching title, artist, version and track position. It allows a single offset of up to 5 ms and a constant gain. The aligned signals must reach 99.999% correlation across the recording and agree in short windows of up to 20 ms. A changed passage can fail this check even when the overall score is high. Only quiet padding may fall outside the aligned audio.

MIXIE keeps the source paths and hashes for both copies. Their original files follow the usual library and ZIP verification rules before cleanup. This check runs on incoming albums and leaves existing library files alone.

When the catalog cannot settle the edition, MIXIE can organize a consistently tagged album from its own tracklist and cover. It records that the information came from the files. Conflicting recording evidence or an unexplained gap in the tracklist can still require a decision.

If verified recordings disagree on the performer of the same song and version, MIXIE can keep a supplied artist that agrees with the album artist. The complete fingerprint lookup must support the exact title and credit with a top score. That same recording must also beat each competing artist on timing by more than 50 ms, or more than a second when catalog lengths are rounded to seconds. This preserves the credit without assigning a recording or release ID.

For example, if every track on a fully numbered album matches its printed position and recording, an extra instrumental suggestion for one song can be left aside. A compilation can retain a named edit when its own fingerprint supports that edit and the listed version is too long. These decisions preserve the supplied labels and order without claiming a particular pressing or writing a guessed recording ID.

## Interrupted lookups

Auto-Ingest keeps a list of temporary identification failures during the scan. After the other albums finish, it retries each eligible album once before starting backups. It checks that the staged files still match and that no saved decision needs attention. Unchanged files can reuse fingerprints and successful recording lookups from this run. A service cooldown can postpone further requests until a later run.

An unresolved outage appears under **Awaiting provider**. A recording or edition that needs a decision appears under **Needs review**. A successful retry follows the usual verification, library backup and cleanup steps. The retry pass never repeats a failed write.

## Tags and artwork

| Field | How MIXIE fills it |
| --- | --- |
| Album artist | Use a consistent album credit or a clear majority lead artist. Normalize the whole credit `Various Artists` while preserving individual performers. |
| Track total | Use the matched disc's tracklist. A complete, consistently numbered local disc can supply its own count. |
| Disc number and total | Omit both tags on a verified single-disc album for Rockbox. Keep disc numbering on multi-disc albums. |
| Genre | Use the most common usable genre on the album. If none is available, use `Unknown`. |
| Release date | Use supported release information or a consistent date from the tracks. |

MIXIE checks embedded and packaged artwork first. It can look up a missing cover in the Cover Art Archive. If a release or cover needs a decision, both can be selected in Review.

Auto-Ingest compares front images by appearance so different filenames, resolutions and JPEG encodings can represent the same cover. It checks small regions as well as the whole image to catch changed text and labels. For equivalent covers it favors higher resolution, then lossless images or finer JPEG compression. A saved cover choice takes priority. Existing embedded pictures stay intact, and distinct scans go into the album's Extras folder. A retest reuses matching files with their original spelling. MIXIE checks existing receipts and archives before upgrading a folder cover and saves a rollback copy for an upgrade.

## Import, backup, and cleanup

MIXIE writes tags on working copies and verifies the files it places in Music Library. It stores one [verified ZIP per finished album](BACKUPS.md) under `.backups/Library/Artist/Album.zip`. Each ZIP includes the disc folders, artwork, and other library files. Download receipts record hashes only. A complete staged album can still be imported and backed up if its original download is gone.

After import, MIXIE checks whether any grouped copy was already in the album folder. The extra file must match a grouped source by checksum and have no separate destination in that import. MIXIE checks the recording, version, disc, track position and audio quality again. It verifies the new album ZIP, keeps the previous ZIP in `.backups/Retained/` and saves both tracks' checksums before removing the extra file. You can also [check one album offline](LIBRARY_RETEST.md#remove-a-confirmed-extra-track-offline).

When a repeat purchase contains different audio, Review can offer to keep the existing recording. Choosing that option allows the incoming copy to be discarded after verification. Save it elsewhere first if you want both. Decisions made under the old original-download backup policy require a new choice.

Once the library copy and its backup verify, MIXIE clears the finished album from Review and organized staging. In an artist folder, cleanup can retire complete album subfolders when the receipts account for every track and no pending album uses those files. A shared ZIP or a folder of interleaved tracks stays intact until the whole delivery verifies.

Before moving anything, MIXIE records the cleanup in the finalization journal. It checks the quarantined files and the library backups again before deleting the copies. The remaining files keep their original transaction ID, so saved review decisions and retest results still refer to the same tracks.

## Sync

The [H2 preset](SYNC.md#level-playback-on-the-h2) enables JPEG covers and track loudness tags. When requested, FFmpeg measures the track before MIXIE writes and verifies ReplayGain metadata on the player copy. The local measurement cache contains checksums and numbers only.

Optional [device backups](SYNC.md#back-up-and-restore-a-player) have a separate folder scope and confirmation. Automatic mode verifies a snapshot under `.backups/Devices/` before music transfers. Restore checks the destination against the preview before writing each file.

For artwork, choose JPEG in Sync. MIXIE converts artwork on the device copy, preserves picture roles, and writes the JPEG format into the audio tag (`image/jpeg` where applicable). Sync leaves the Music Library and its backups unchanged. A cover conversion failure defers the rest of the affected album. Storage and verification errors stop the transfer.

To check device compatibility, sync a track with an embedded PNG, read back the JPEG from the device copy, and check that the H2 displays it. Compare the library file's checksum before and after sync.
