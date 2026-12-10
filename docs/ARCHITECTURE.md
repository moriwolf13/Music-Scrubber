# How MIXIE handles an album

## Inbox and staging

Auto-Ingest scans the current Inbox and `.staging/`. It rebuilds the review queue at the start of each scan. Import receipts let MIXIE verify earlier work and finish an interrupted backup or cleanup.

A fresh checkout stages downloads in their original folder layout. Installations with album-folder staging enabled read local tags with Mutagen and group matching tracks under `Artist - Album`. Capitalization differences can match, and a missing album tag can take its provisional name from the source folder. The staging records keep track of which downloads supplied each file.

## Recordings and editions

MIXIE fingerprints tracks with Chromaprint, looks up recordings through AcoustID, and compares the album against MusicBrainz tracklists. A compatible release maps each supplied track to a distinct disc and track position. Among otherwise compatible editions, MIXIE prefers the selected region and falls back to worldwide releases. The defaults are US and explicit.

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

MIXIE writes tags on working copies and verifies the files it places in Music Library. It stores finished album ZIPs under `.backups/Library/` and archives available original downloads under `.backups/Originals/`. A complete staged album can still be imported and backed up if its original download is gone.

Once the library copy and its backup verify, MIXIE clears the finished album from Review and organized staging. A shared download stays in the Inbox while it still contains unresolved music. Checksums, receipts, and a cleanup journal let MIXIE resume interrupted work.

## Planned DAP Sync

For the HiFi Walker H2 running Rockbox, sync will embed every picture in the device copy as JPEG. It will convert PNGs and other formats, reuse compatible JPEGs, preserve each picture's role, and write the JPEG format into the audio tag (`image/jpeg` where applicable). The Music Library and its backups are read-only inputs.

To check device compatibility, sync a track with an embedded PNG, read back the JPEG from the device copy, and check that the H2 displays it. Compare the library file's checksum before and after sync.
