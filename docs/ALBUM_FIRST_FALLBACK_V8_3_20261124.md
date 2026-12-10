# MIXIE v8.3 — album-first after failed catalog evaluation

Release-critical scope: normal Auto-Ingest, not Manual Review and not GUI cosmetics.
Built exclusively for MIXIE Metadata Fallbacks v8.2, on the user-provided
v7/v8 handoff line. Refuses modified source files, preserves previous code and
never changes music files during installation.

## What changed
- A coherent delivered album with independent fingerprint matches is no longer
  forced into Manual Review *solely* because an exact MusicBrainz edition could
  not be independently selected.
- The fully supported catalog path is still the first choice. A source-consistent
  plan may be proposed only after a completed catalog comparison fails.
- The already established source-consistent requirements still apply: managed
  provenance, coherent album/artist/title tags, contiguous track numbers,
  consistent permitted artwork, no duplicate song versions, trustworthy disc
  structure, and supported totals or local count fallback.
- Matched audio must agree with supplied titles and artist credits. Conflicting
  recording IDs, possible alternate versions, incomplete provider responses,
  retryable provider errors, incorrect song labels, missing artwork and partial
  source deliveries remain for review.
- Source-consistent imports do **not** claim a MusicBrainz recording ID and do
  not rewrite titles from guesses. The same album manifest, source hashes,
  chosen artwork and proposals are rechecked at commit time.
- Catalog mappings that already qualify preserve existing independent evidence,
  archive/receipt provenance and cleanup safeguards.

## What this deliberately does not fix
- Wrongly named tracks with no independent identification evidence
- Genre prediction without supported artist/album evidence
- Catalog partial merge into an already completed or different library album
- All 20 queued albums; several genuinely have duplicate song versions or
  ambiguous fingerprints and may still require review
- Textual GUI end-of-run Review Now/Later user interaction

## Tests
30/30 source-librarian focused tests passed in disposable offline environment,
including real FLAC working-copy commit for post-catalog fallback and archive
preservation for zero-candidate source delivery. 21 acceptance tests passed,
3 skipped, 2 provider-shim errors (no new acceptance failures); local Quick
checks still have pre-existing absent MusicBrainz client errors. Run both
Quick and Full Diagnostics on the Steam Deck before production Auto-Ingest.
