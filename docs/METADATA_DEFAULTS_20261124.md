# MIXIE metadata defaults (2026-11-24)

These user-selected defaults are descriptive output policy, **not recording, album-edition, or archive-verification evidence**. Never alter an original source in Inbox or `.staging`. All tag changes happen on temporary copies, verified before library placement; archive and safe cleanup requirements remain unchanged.

- **Album artist:** the independently corroborated release's credit wins. Without one, a dominant primary artist (at least 80% of explicit song credits and at least four tracks for non-unanimous data) can supply a display fallback; a genuinely mixed collection with at least three distinct primary credits uses `Various Artists`. This metadata inference does not authorize release or track identity.
- **Track total:** verified parent release positions control the output total. Even when a partial album lacks enough independent evidence to rewrite source *track positions*, it may correct an existing `track_total` if every delivered track is accounted for by a known parent release. The commit rechecks the exact per-disc total. Other track-number conflicts can still require review. For offline, user-reviewed albums without credible release evidence, the eventual local-count fallback must be built into the review interpretation flow; this patch does not bypass review of unidentified audio.
- **Single disc:** a confirmed one-disc album removes the entire disc-number/total family, including ID3 aliases, for Rockbox display. Multi-disc output retains verified disc information.
- **Genre:** if no real genre appears in the current album, MIXIE may use consistent genres from other verified/staged albums by the artist. If none is available after verified output corrections, each working copy gets `Unknown` explicitly. This is a **display fallback**, not a classified music style or online identification evidence. Mixed real genres remain unchanged. Source-only `Unknown`/`Unclassified` placeholders are cleaned before the final fallback. Manual review continues to reject `Unknown` as *evidence*.

## Scope limits and next-stage work

The 26 deferred albums are primarily **recording/release identification** failures, not missing metadata. One metadata-only failure is directly visible: Dead as Disco's 23-vs-34 track total. The ABBA 96-candidate budget and other ambiguous/absent recording identities need a separate, tested discovery/matching change. This patch does not alter those identity gates or finalizer.

## Safe verification

Run Quick Diagnostics and Full Diagnostics on a disposable offline test workspace before any production ingestion. The patch updates the old genre-fallback expectations in `test_final_metadata_stabilization.py` and adds focused synthetic MP3/FLAC tests. The installer verifies exact source/test hashes and backs up code without writing to production music, review ledgers or archives.
