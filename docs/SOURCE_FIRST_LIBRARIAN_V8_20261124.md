M.I.X.I.E. SOURCE-FIRST LIBRARIAN v8 • Thanksgiving 2026

What this changes
=================
This is a bounded FIRST lane for a managed, fully sequenced downloaded album
whose existing tags form a coherent album, whose supplied cover is unambiguous,
and whose AcoustID scan does not independently contradict the song identities.
It organizes music using original tags and verified artwork instead of needing
all tracks to have matching MusicBrainz recording IDs. It preserves source
track names; it is NOT automatic identification of wrong song names.

If this first lane cannot confidently account for the package, MIXIE falls
back to the unchanged fingerprint/release engine and Manual Review. Existing
v7 identification, patch policies and GUI are preserved.

Requirements for a source-consistent album
=========================================
* A committed managed staged delivery (no legacy, unpinned input).
* Album names, artists, titles and numbering coherent across ALL files.
* Contiguous, unique track order per disc and consistent existing totals.
* A unique supplied cover, or visually agreeing packaged front covers.
* No independent fingerprint match contradicting a supplied title or artist.
* At least two tracks except an explicitly named Single.
* No duplicate title/single-version collisions, conflicting album-artist tags,
  art disagreements or unexplained partial-disc structure.

It does NOT automatically fix mislabeled titles without outside evidence,
identify an artless offline soundtrack, or assert catalog first-release dates.
Missing dates remain missing rather than being fabricated. Missing genre gets
'Unknown' on a verified working copy. Source track totals may be derived from
the delivered complete sequence, not represented as an official catalog total.

Safety
======
* New receipt provenance 'source_consistent' explicitly distinguishes this
  organizational evidence from independently verified recording identity.
* The existing source fingerprint/manifest and artwork/working-copy checks run
  AGAIN at commit; any altered source is rejected.
* All original audio, staging assets and prior review data are preserved by
  the installer; only six named code/docs/test files are changed.
* Auto-Ingest's existing archive/cleanup safeguards remain mandatory; the
  installer itself NEVER runs Auto-Ingest or deletes input music.

Only install on your exact v7 source; the guarded installer refuses divergent
files without modification. Full Deck diagnostics and a small real Auto-Ingest
run are required before calling this release ready.
