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

The runner prints the path to its detailed log under `.mixie_logs/`. Use the full suite for changes to imports, archives, or source cleanup. Tests that need an optional local replay skip when the fixture is absent.

## Where the code lives

| Area | Entry points |
| --- | --- |
| Launch and desktop UI | [Launcher](../mixie.py), [Qt workstation](../src/mixie_qt.py), [review screen](../src/mixie_qt_review.py) |
| Ingest and staging | [Ingest workflow](../src/mixie.py), [Inbox sorting](../src/sort.py), [album grouping](../src/mixie_staging.py) |
| Matching and tags | [Audio fingerprints](../src/audio.py), [release lookup](../src/lookup.py), [tag reading and writing](../src/tag.py) |
| Library and backups | [Library merge](../src/mixie_library_merge.py), [archive and cleanup](../src/mixie_finalizer.py), [library retest](../src/mixie_full_retest.py) |

Keep music, credentials, run logs, and local recovery records outside commits. Receipts and staging records belong to the running installation and may be needed to finish interrupted work.
