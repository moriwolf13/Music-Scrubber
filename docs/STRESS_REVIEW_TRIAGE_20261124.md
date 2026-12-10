# MIXIE stress-test queue observations — 2026-11-24

Source: transcript supplied in development chat after the 32-album run. This
is a diagnostic classification, not an audio/release validation or user review
decision.

- Workload: **32 unique album scans**, 0 exact-audio duplicates.
- **26** deferred for review, **6** already verified, **0** engine errors,
  **0** newly imported albums. No sources were purged in this run.
- The six previously imported albums were Never Fade Away, Archangel,
  Black Dog, A Like Supreme, The Ballad of Buck Ravers, and Rule #34 - Single.
- ABBA — The Singles (The First Fifty Years): **96/96** release evaluation
  budget reached; the remaining candidate space was not evaluated. Do not
  assume the 38-track edition has been identified.
- For One Night Only (Dead as Disco Soundtrack Vol 1): the 23-track delivery
  matched a musical release with **34 tracks** but a conflicting embedded
  `track_total` (Authority.flac, 23 vs. 34). Preserve the distinction between
  a partial release subset and an approved full-edition tracklist.
- Will Wood — "In case I make it,": two displayed Sex, Drugs, Rock 'n' Roll
  entries, one MATCHED and the other NEEDS REVIEW. Treat as distinct files
  pending recording/disc/edition evidence.
- Cyberpunk: Endgame — five Spirit Machines tracks have no preliminary match.
- Large multi-track items including Creeper, Caravan Palace, Tally Hall, and
  Dead as Disco illustrate why individual MATCHED statuses are not evidence of
  complete release authentication.
- Multiple one-track deliveries have local album names that may not describe a
  stand-alone single; do not force single-edition identities on title text.
- The two mixed deliveries for Fish in a Birdcage and Samurai feat. Refused
  retained their original + staged source because unresolved albums share
  those deliveries with previously verified albums. This is expected safe
  behavior, not permission to purge.

Next ingestion analysis should use the actual saved review evidence and source
manifests (with sensitive/audio bytes excluded) before changing the matching
algorithm. The GUI work in this handoff does not modify these outcomes.
