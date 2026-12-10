# MIXIE Thanksgiving Release Priority v6 (2026-11-24)

## Scope

Prioritize release candidate evaluation *before* hitting the existing bounded MusicBrainz evaluation budget. This change affects evaluation order only, not audio verification or import/archive authorization.

1. First, evidence from **distinct independently fingerprint-identified local files**: releases containing more accepted recordings rank higher. Alternative verified candidates are weaker evidence and never add multiple votes for one source track.
2. Next, official status and named album/title/artist similarity. An explicit nonofficial status prevents that release from becoming the automatic baseline; absent status is unknown, not proof of official status.
3. Approximate available media track counts: near is preferable, but no strict count equality and no exclusion of partial/deluxe/multidisc candidates.
4. Approximate duration: total is compared **only** for demonstrably complete release summaries of equal count; for partial albums, use lengths of *identified overlapping songs* where available. Missing lengths are unknown, never mismatches.
5. Digital media, standard release, edition suffix: tie breakers when the source did not expressly request a deluxe/live/remix/other edition. Existing strict musical-version and output-selection rules are retained.

Release-list summaries already captured from recording lookups supply the ranking. This pre-ranking does not make additional online calls. The existing catalog-search fallback and total MAX_RELEASE_EVALUATIONS=96 stay intact; if candidate evidence is genuinely ambiguous or the budget is exhausted, MIXIE must still require review rather than guess.

No changes to the review queue, archive finalizer, music library, GUI, metadata writing or source-retirement logic. No new user action needed to use the ranking: normal Auto-Ingest uses it automatically.

## Validation

`tests/test_release_priority_v6_20261124.py` checks more than 100 candidate IDs, match coverage priority, official status, fuzzy count, full and partial duration comparison, digital preference, explicit deluxe source labels, no unexpected provider I/O, preservation of all nominated IDs and hard refusal to approve known nonofficial sources.

Install **only after** MIXIE v5 from Nov 24 is installed. Guarded installer refuses unknown file hashes, backs up original code and checks the ingest lock. Run Quick and Full Diagnostics using the existing pretty runners on your Steam Deck before normal ingestion.
