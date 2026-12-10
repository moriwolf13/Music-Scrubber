# MIXIE v8.1 — Source-first acceptance/commit guardrails (24 November 2026)

This repair is built for **exactly v8**, including the six-file v8 installation.
It changes no track files, stages, archive receipts or review queues.

## Why this is needed

v8 checked the source-consistent lane before fully usable independent recording
evidence. That accidentally changed 14 historical end-to-end acceptance cases
covering matched releases, redelivery, original archives, and source cleanup.
Those are legitimate regressions, not tests to suppress.

## v8.1 behavior

The source-consistent route is now restricted to a completely assessed provider
scan with no recording candidates and no provider errors, plus a managed, coherent,
fully sequenced, illustrated album with at least one explicit source track total.
If any independently matched recording exists, the existing MusicBrainz
identification and commit logic takes precedence. Unavailable or partial
MusicBrainz/AcoustID evidence does **not** authorize source-first publication.
Conflicting tags, versions, positions, artwork or unknown album labels still defer.

The source album route retains its `source_consistent` provenance: it preserves
supplied labels, but doesn't claim to authenticate them or automatically correct
a mislabeled track. One known total may be used to fill other missing totals when
the delivery's numbers are complete and consistent. A collection with no
explicit track-total hint uses the older identification or review route.

## Tests

Added offline guardrail tests for independent identification precedence, absent
source totals, provider incomplete/failed audits, candidate ambiguity, and a
full normal Auto-Ingest -> library -> Originals/Library ZIPs -> cleanup run with
disposable FLACs. The existing acceptance tests are unchanged.

On your Steam Deck, run Quick and Full Diagnostics before a live import.
No actual Inbox, staged audio, library outputs or review data is modified by
installing this patch. Only the named code, test, and documentation files change.
