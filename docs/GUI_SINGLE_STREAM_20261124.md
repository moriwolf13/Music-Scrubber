# OMNIWOLF single-stream GUI milestone (2026-11-24)

This builds on **MIXIE GUI Event Bridge v1** and replaces the separate album/details and terminal/event-stream panes with **one vertically scrolling ingest timeline**.

- Two combined setup steps reflect the engine's existing `Checking and staging Inbox` progress; they are not claims of two separately verified operations.
- Structured album start, pass, track scan, tag proposal/verification and album result events update a single album card.
- The active album remains expanded. A result collapses its card to `ARTIST | ALBUM  STATUS`. Tap the row to expand it again, then tap it to collapse. Tapping selects it for **Copy Album**.
- Album-status colors represent the album outcome. A green *preliminary recording match* remains distinct from an independently verified album/library import.
- Full transcripts remain in `.mixie_logs/gui-runs`; the GUI does not truncate these, even though generic operation output displays at most 180 recent lines.
- End-of-ingest GUI offers **Review Now** and **Later**, using the saved review queue. Review Now opens the review list. **The full manual decision editor is still the existing terminal editor** behind the review-screen button; converting it into touchscreen controls is a separate feature.
- No modifications to `src/mixie.py`, `sort.py`, lookup, metadata policy, receipt verification, ZIP archival, source cleanup, or review state files.

## Known limitation

Textual v8.2.8 was not installed in the patch-authoring environment. Non-GUI tests and a stubbed UI-state simulation ran, but the actual UI must be verified on the Steam Deck. GUI regression tests that need Textual are deliberately skipped here and should run on the Deck.

## Desired next milestones

1. Native touchscreen-friendly Manual Review editor (release/track/artwork selectors), preserving explicit approvals and recovery protections.
2. Fine tune layout for narrow touchscreen sizes.
3. Diagnose the 26 review requests with full `.needs_review.json` evidence and detailed per-album diagnostics. A fingerprint candidate does not authorize a release mapping.
