# MIXIE Thanksgiving Album Context v7 (November 24, 2026)

## Intent

This small change aims at a *full album missing exactly one recording identity*,
like the saved Creeper evidence showing 14 independent matches from 15 songs.
The prior all-or-nothing album cohort can fail if an already independently
identified song is missing its duration metadata. Its independently supported
recording mapping is still valid. This new residual path runs **after** the
normal evaluator has independently mapped every other file.

## Exact safeguards

- Full, complete, position-unique release with at least five local tracks.
- Exactly one unmatched source and one unused track position; no evaluation
  errors or conflicting position assignments.
- All other supplied files have complete independent verified MusicBrainz
  recording matches whose IDs match their mapped release entries.
- Unidentified last file has a complete, error-free recording assessment and
  **zero** eligible recording candidates; no audio-vs-version alternatives.
- Its own decoded fingerprint duration is known and no more than **0.5 seconds**
  from the one remaining release track; missing duration is never zero.
- The untrusted original title is used **only to corroborate** the last song:
  its normalized name must exactly match the single unique track name in the
  release, including material live/remix/edit qualifiers.
- This grants a contextual *song position*, NOT a independently verified MBID
  or permission to bypass full album consensus/edition, metadata and archive
  safety. All unrelated music, one-track releases, partial albums, provider
  failures and conflicting versions remain review cases.

This cannot solve ABBA's 1490 competing releases, Will Wood's extra single,
Tally Hall's bonus and nonstandard songs, or music with no fingerprints.
Saved review evidence can be older than the current recheck; the actual
impact must be measured by `mixie.py --check-pending` on the installed Deck.

## Validation

Ten focused synthetic regression tests cover the narrow positive case and
untrusted titles, missing/distant durations, duplicated catalog names,
competing verified/probable recordings, insufficient anchors, provider
incompleteness and version conflicts. Use Quick and Full Diagnostics on the
Deck before any actual Auto-Ingest. No music/state changes occur during install.
