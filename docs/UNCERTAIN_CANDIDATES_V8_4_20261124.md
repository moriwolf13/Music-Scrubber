# MIXIE v8.4: keep source-consistent music when fingerprint suggestions are inconclusive

Built against the installed v8.3 code; no previous safety/archival code is removed.

The user-submitted source triage on 24 Nov found 11 first-gate rejections
caused by candidate-list presence, plus four actually caused by the one-song
album-name rule (a v8.3 diagnostic label was off by one), two by source/catalog
title disagreements, two by missing/out-of-sequence track numbers, and one
without saved audio evidence. These are FIRST blockers, not a success forecast.

Changes:
- Complete error-free `needs_review`/`unidentified` audio candidates are no
  longer blanket blockers. Only weak/rejected candidates are disregarded;
  credible `verified` and `probable` candidates must have usable titles and be
  compatible with source title, artist and material live/remix/version tags.
- Independent accepted fingerprint evidence still takes priority over the
  source-first route and mismatches defer to review.
- Incompletely hydrated credible candidates, provider outages, album identity
  conflicts, bad/inconsistent art, duplicate titles and unsafe numbering still
  go to review. `source_consistent` never claims a verified MusicBrainz ID.
- For a *clearly named standalone Single*, and ONLY if the track-number tag is
  absent, assign local track 1 and track total 1 on a working copy. Existing
  numbering is never overwritten by the shortcut.
- An isolated track labeled as part of a full parent album (e.g. Ta-Dah) still
  requires review; inferring a 1-track parent edition would be misleading.

Limitations:
- ABBA has incomplete provider/catalog evidence, which remains blocking.
- The patch will not auto-rename disputed Creeper/Bo Burnham titles, infer a
  partial album's missing parent totals, merge Panic into an existing album,
  or repair the GUI review handoff.
- An initial rejection can conceal additional restrictions; new triage is
  informational and does not bypass normal Auto-Ingest commit checks.

Local tests: 38/38 source-first tests in disposable offline workspace passed,
including a real single-file FLAC commit. Acceptance: 21 passed, 3 skipped,
2 known MusicBrainz substitute errors also seen in previous patch's local
sandbox. Full Quick/Isolated regressions MUST pass on user's Steam Deck.

INSTALL: close MIXIE first; in this ZIP folder run
  python3 install.py --root ~/MIXIE-Lab/Scrubber --check
  python3 install.py --root ~/MIXIE-Lab/Scrubber --apply

READ-ONLY TRIAGE after install (before a new long check):
  .venv/bin/python ~/Downloads/MIXIE_UncertainCandidate_Fallback_v8_4_20261124/mixie_v84_source_triage.py --root ~/MIXIE-Lab/Scrubber
