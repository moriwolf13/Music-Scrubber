# MIXIE v8.2 — default metadata on verified independent copies

Built for the installed MIXIE v8.1 source-first guardrails; requires the exact
installed v8.1 files and refuses unexpected code modifications.

## User-selected metadata defaults

- Album Artist: preserve an established Album Artist; otherwise take the coherent
  primary track artist, with Various Artists for genuine mixed-artist compilations.
- Track Total: preserve independently verified complete-release/disc counts. For
  coherent *source-consistent* deliveries with no trustworthy release count, use
  the number of supplied sequential tracks as a local organizational default.
  This is not a claim that a larger commercial release has no missing tracks.
- Genre: preserve real genre tags. Where a source-consistent album has at least
  two agreeing existing genre tags and no opposing classification, use that value
  for missing tracks. When no real genre remains, look for the existing catalog
  consensus for the same primary album artist (not Various Artists). All
  remaining unclassified final outputs get the literal `Unknown` per track.
  Never replace known or conflicting genres with an invented classification.
- Disc Total: recognize one disc internally but remove DISCNUMBER=1 and
  DISCTOTAL=1 entirely on single-disc output; keep actual multi-disc tags.

## Source-consistent lane

A complete, coherently numbered, illustrated source delivery with three or more
tracks no longer requires any preexisting Track Total hints. Two-track/one-track
deliveries with no total remain in review unless stronger evidence is found.
This policy is for local organization; it does not certify MusicBrainz identities
or repair wrong song names, and it cannot override contradicting audio evidence.
Existing matched-catalog, provider-error, filename/title conflict and archival
safety rules remain in place.

## Verification

All metadata additions are written ONLY to independent temporary copies, read
back, and verified before library publication. Staged original source bytes,
archive/receipt data, source-cleanup gates, and GUI code are not changed by this
installer. Do not install while MIXIE is ingesting music.

The test formerly expecting a blank genre for an otherwise unclassified track
on a mixed Rock/Pop album now expects the user-selected explicit `Unknown` on
that single track, without assigning Rock or Pop to the other tracks.

Run Quick and Full Diagnostics on Steam Deck, followed by a normal ingestion
and archive check. The local substitute MusicBrainz client cannot validate two
historical provider-error acceptance tests; the Deck's real dependency setup
is authoritative.
