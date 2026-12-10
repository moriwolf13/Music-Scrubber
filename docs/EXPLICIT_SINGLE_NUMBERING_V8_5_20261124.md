# MIXIE v8.5 — source-consistent explicit singles with inherited track positions

Built against exact v8.4 source hashes. This is a deliberately narrow repair,
not a blanket approval of 20 queued albums. The 2026-11-24 v8.4 triage reported
3 supplied numbering gaps: two explicitly labeled one-track Singles and one
3-track game-radio compilation. Eight others are one-track *excerpts* from a
larger album and must not be falsely labeled as complete standalone albums.

When a one-track delivery is explicitly titled `<same song title> - Single`,
MIXIE may normalize inherited parent numbering like `07/18` to `01` and local
track total `1` in verified working copies, only if all other source-consistency
checks pass. The artist/song name, cover art, independent audio checks, provider
completeness checks and source hash safeguards remain mandatory. No song is
renamed or reidentified merely because this repair applies. `source_consistent`
remains descriptive source evidence, NOT independently verified recording ID.

A new snapshot-bound numbering pathway is narrowly limited to `track_number`
and `track_total` with value=1 and `source='coherent_source_album'`.
It never claims user approval or verified release position. This candidate
requires full Quick and Isolated diagnostics on Steam Deck before live use.

It does NOT fix 89.7 Growl FM's numbering gaps, ABBA's incomplete provider
evidence, disputed Creeper/Bo Burnham versions/titles, the eight excerpts,
Panic's receipt-safe partial merge, or the Textual GUI Review Now/Later prompt.

Local source-first tests include real disposable FLAC commit and unchanged
original verification. The local general Quick suite has the same 12 errors
from the incomplete MusicBrainz stub that appeared before this patch. Only
successful Deck diagnostics count as a full release gate.
