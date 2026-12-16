# Development

## Run the tests

Run tests from the repository root using the [project environment](../README.md#install-and-launch). The runners copy the code and test data into a temporary directory with its own home, Inbox, staging area, and Music Library. Provider responses are supplied locally.

```sh
.venv/bin/python -I -B tests/run_quick.py
.venv/bin/python -I -B tests/run_isolated.py
```

To run one module, pass its name to the isolated runner. For example, this runs the tests for finding releases by album name and matching a single track to a larger release.

```sh
.venv/bin/python -I -B tests/run_isolated.py test_named_release_discovery
```

To check duplicate audio, cover handling and conflicting artist credits together, run

```sh
.venv/bin/python -I -B tests/run_isolated.py test_audio_copies test_front_covers test_source_credits
```

The runner prints the path to its detailed log under `.mixie_logs/`. Use the full suite for changes to imports, archives, or source cleanup. For a larger run, set `MIXIE_TEST_TIMEOUT=900` before the command to allow up to 15 minutes. Tests that need an optional local replay skip when the fixture is absent.

## Find the code

Start with the action you want to change. The [launcher](../mixie.py) starts the Qt workstation for `--gui`. [The command handler](../src/mixie.py) owns the application lock and hands work to the feature modules.

| Action | Start here | Follow the data |
| --- | --- | --- |
| Stage an Inbox drop | [Sort](../src/sort.py) | [Album folders](../src/mixie_staging.py), [tag pairing](../src/ingest/pairing.py), [live discovery](../src/ingest/discovery.py) |
| Ingest an album | [Workflow](../src/ingest/workflow.py) | [Release plan](../src/ingest/plan.py), [verify and publish](../src/ingest/publish.py), [finish staging](../src/ingest/finalize_staging.py) |
| Resolve tied recordings | [Whole album comparison](../src/ingest/album_match.py) | [Release tracklists](../src/mixie_delivery_context.py), [source tags](../src/mixie_source_librarian.py), [matching tests](../tests/test_album_match.py) |
| Check a numbered album | [Supplied sequence](../src/ingest/source_sequence.py) | [Retest cases](../tests/test_retest_matching.py), [retest procedure](LIBRARY_RETEST.md) |
| Compare edition names and credits | [Title and version rules](../src/ingest/edition_match.py) | [Review choices](../src/reviewing/edition.py), [matching tests](../tests/test_album_match.py) |
| Inspect a past run | [Run reports](../src/mixie_runlog.py) | [History limits](../src/reviewing/session.py), [Sync](../src/sync/transfer.py), [migration](../src/backups/migration.py) |
| Contact a provider | [AcoustID](../src/providers/acoustid.py) | [MusicBrainz](../src/providers/musicbrainz.py), [Cover Art Archive](../src/providers/covers.py) |
| Identify a track | [Audio and fingerprinting](../src/audio.py) | [Catalog lookup](../src/lookup.py), [recording versions](../src/mixie_versions.py), [container checks](../src/media/streams.py) |
| Decide which copies to keep | [Duplicate checks](../src/ingest/duplicates.py) | [Fingerprint matches](../src/ingest/fingerprints.py), [audio comparison](../src/media/copies.py), [album and single ownership](../src/ingest/ownership.py) |
| Read or change tags | [Tag](../src/tag.py) | [Album defaults](../src/mixie_album_defaults.py), [artwork](../src/mixie_artwork.py), [recording credits](../src/mixie_recording_tags.py) |
| Review a release | [Review](../src/review.py) | [Questions](../src/reviewing/questions.py), [decisions](../src/reviewing/decisions.py), [edition selection](../src/reviewing/edition.py) |
| Verify backups | [Album ZIP writer](../src/backups/library.py) | [Missing albums](../src/backups/retention.py), [history cleanup](../src/backups/retirement.py), [recording checks](../src/backups/coverage.py) |
| Recover old recordings | [Storage page](../src/gui/storage.py) | [Space and progress](../src/backups/storage.py), [recovery and parked retests](../src/backups/migration.py) |
| Finish a delivery | [Finalizer](../src/mixie_finalizer.py) | [Shared album folders](../src/ingest/album_cleanup.py), [archive paths](../src/archive.py), [earlier cleanup](../src/ingest/cleanup.py), [retest](../src/mixie_full_retest.py) |
| Sync a device | [Planner](../src/sync/planner.py) | [Profiles](../src/sync/devices.py), [paths](../src/sync/files.py), [music and art](../src/sync/music.py), [transfers](../src/sync/transfer.py) |
| Level playback | [ReplayGain measurements](../src/sync/loudness.py) | [Prepare a copy](../src/sync/transfer.py), [verify tags and audio](../src/sync/music.py) |
| Back up a player | [Device backup page](../src/gui/cards.py) | [Inventory, ZIP verification and restore](../src/sync/snapshots.py) |
| Change a screen | [Main window](../src/gui/window.py) | [Ingest](../src/gui/ingest.py), [review](../src/gui/review.py), [sync](../src/gui/sync.py), [controls](../src/gui/widgets.py) |

## Trace a problem

For an incorrect track total, start at `complete_disc_sizes` in Tag. Check the local coverage calculation in [the source librarian](../src/mixie_source_librarian.py) and the approved totals in Review. Add an example to [the library tests](../tests/test_library_only.py). A two-disc release with 12 and 6 songs should keep 12 and 6 in the track totals. An incomplete disc needs independent evidence.

For an unexpected Sync replacement, inspect the action and reason in `preview`. The planner compares the two inventories and builds actions. Only `apply` executes the selected actions after rechecking the inputs. The [Sync tests](../tests/test_sync.py) show how to simulate a player in a temporary folder.

## Add a setting

1. Add a default and validation in [configuration](../src/mixie_config.py). Give older settings files a safe default. For device preferences use `Options` in the Sync profiles module.
2. Connect the control in the appropriate Qt page. Keep the policy in the feature module so command-line runs use the same rules.
3. Exercise save, reopen, cancel and an older configuration in isolated tests. Add new source paths to `SOURCE_FILES` in [the test runner](../tests/run_isolated.py).
4. Run the affected module, then the full suite before changing any music.

The legacy Textual and web screens live under [tests/legacy](../tests/legacy). The runner uses them for compatibility checks. Install `textual==8.2.8` in the test environment for the legacy interface tests. The desktop launcher uses only Qt.
