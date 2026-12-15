# How MIXIE handles an album

## Inbox and staging

Auto-Ingest scans the current Inbox and `.staging/`. It rebuilds the review queue at the start of each scan. Import receipts let MIXIE verify earlier work and finish an interrupted backup or cleanup.

A fresh checkout stages downloads in their original folder layout. Installations with album-folder staging enabled read local tags with Mutagen and group matching tracks under `Artist - Album`. Capitalization differences can match, and a missing album tag can take its provisional name from the source folder. The staging records keep track of which downloads supplied each file.

## Recordings and editions

MIXIE fingerprints tracks with Chromaprint, looks up recordings through AcoustID, and compares the album against MusicBrainz tracklists. A compatible release maps each supplied track to a distinct disc and track position. Among otherwise compatible editions, MIXIE prefers the selected region and falls back to worldwide releases. The defaults are US and explicit.

When fingerprints return conflicting results on a named album, MIXIE first checks which official editions appear in the candidates for every file. For example, “Volume Two” and “Vol. 2” can point to the same album. A hit from another band on one song cannot pull that band's entire catalog into this comparison.

The files must fill all positions in a unique order using recording IDs and timing. The printed lengths must fit within one second, and at least two thirds of the tracks must pass the general recording check. A remaining track can qualify only if its sole problem is a general duration discrepancy of at most ten seconds. These allowances apply only to the complete album check. The duplicate check keeps its own timing rules.

MIXIE checks the artist credits and version labels before using this order. It keeps a supported local title, and can restore a truncated title when the recording and printed title agree. Equivalent regional editions can support the same tracklist without assigning a specific pressing. A disagreement sends the album through the regular release comparison and, if needed, Review.

Confirmed duplicate copies can share one review. Distinct editions can coexist in the library. A live take, remix, or remaster that could match more than one track goes to Review.

When the catalog cannot settle the edition, MIXIE can organize a consistently tagged album from its own tracklist and cover. It records that the information came from the files. Conflicting recording evidence or an unexplained gap in the tracklist can still require a decision.

## Tags and artwork

| Field | How MIXIE fills it |
| --- | --- |
| Album artist | Use a consistent album credit or a clear majority lead artist. Individual tracks keep their own credits. |
| Track total | Use the matched disc's tracklist. A complete, consistently numbered local disc can supply its own count. |
| Disc number and total | Omit both tags on a verified single-disc album for Rockbox. Keep disc numbering on multi-disc albums. |
| Genre | Use the most common usable genre on the album. If none is available, use `Unknown`. |
| Release date | Use supported release information or a consistent date from the tracks. |

MIXIE checks embedded and packaged artwork first. It can look up a missing cover in the Cover Art Archive. If a release or cover needs a decision, both can be selected in Review.

## Import, backup, and cleanup

MIXIE writes tags on working copies and verifies the files it places in Music Library. It stores one [verified ZIP per finished album](BACKUPS.md) under `.backups/Library/Artist/Album.zip`. Each ZIP includes the disc folders, artwork, and other library files. Download receipts record hashes only. A complete staged album can still be imported and backed up if its original download is gone.

When a repeat purchase contains different audio, Review can offer to keep the existing recording. Choosing that option allows the incoming copy to be discarded after verification. Save it elsewhere first if you want both. Decisions made under the old original-download backup policy require a new choice.

Once the library copy and its backup verify, MIXIE clears the finished album from Review and organized staging. A shared download stays in the Inbox while it still contains unresolved music. Checksums, receipts, and a cleanup journal let MIXIE resume interrupted work.

## Sync

The [H2 preset](SYNC.md#level-playback-on-the-h2) enables JPEG covers and track loudness tags. When requested, FFmpeg measures the track before MIXIE writes and verifies ReplayGain metadata on the player copy. The local measurement cache contains checksums and numbers only.

Optional [device backups](SYNC.md#back-up-and-restore-a-player) have a separate folder scope and confirmation. Automatic mode verifies a snapshot under `.backups/Devices/` before music transfers. Restore checks the destination against the preview before writing each file.

For artwork, choose JPEG in Sync. MIXIE converts artwork on the device copy, preserves picture roles, and writes the JPEG format into the audio tag (`image/jpeg` where applicable). Sync leaves the Music Library and its backups unchanged. A cover conversion failure defers the rest of the affected album. Storage and verification errors stop the transfer.

To check device compatibility, sync a track with an embedded PNG, read back the JPEG from the device copy, and check that the H2 displays it. Compare the library file's checksum before and after sync.
