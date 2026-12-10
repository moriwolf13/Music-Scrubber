# MIXIE Thanksgiving Auto-Ingest Discovery v5

This change is intentionally **narrow**. It makes the catalog search smarter and allows independently supported, managed, named **single-file partial** releases. It does not reduce fingerprint thresholds, create an identity from a title, loosen archive verification, or delete sources.

## New behaviors

1. When at least one independent fingerprint match exists but no catalog membership names the supplied album, perform a bounded MusicBrainz artist/album exact-title search. For local display labels ending in `- Single` or `(Single)`, also search the unsuffixed name. A search hit *only nominates* editions for full audio matching.
2. A one-track delivery inside a larger parent release can be imported automatically only if all of these agree: independent complete acoustic assessment, source provenance, unambiguous release-to-audio mapping, source artist, source song title, and exact album/artist MusicBrainz metadata. Explicit Single labels must match actual Single release type. A viable competing live/remix recording blocks automation.
3. Conflicting release positions among compatible partial editions require Manual Review. Other incomplete deliveries retain previous 3-independent-anchor rules.

## Known remaining blockers

- AcoustID returns **no recording candidates** for every file in an album: a catalog-only search cannot safely prove any recording identity, so such albums remain in review without this fallback. A separate audio-evidence strategy is needed.
- Multiple verified live/remix/recording versions with no unique audio assignment remain in review.
- Compilation assemblies such as 89.7 Growl FM may lack a trustworthy release album-artist hint.
- Albums containing local extra files outside a candidate release still need reconciliation.
- Albums like ABBA with many competing recording IDs and exhausted budgets need a separate candidate prioritization improvement and release evidence.
- Full native touchscreen Manual Review is not part of this identification patch; the installed GUI still hands off to the terminal editor.

## Safe test commands

```sh
.venv/bin/python -I -B tests/run_quick.py
.venv/bin/python -I -B tests/run_isolated.py
```

Synthetic fixture test: `test_thanksgiving_discovery_v5.py` verifies both successful and refused paths with network disabled. No production album inventory or user library is touched by the patch installer.
