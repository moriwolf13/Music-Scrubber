# Retest the Music Library

Retest sends a fresh copy of the finished library through Auto-Ingest. The live library stays in place, so MIXIE can reuse existing recordings. Normal ingest and review decisions can still update the library.

## Before starting

Finish outstanding reviews and clear pending work through MIXIE. Retest requires an empty Inbox and no staged files. It checks the space needed for the Inbox and staging copies, then verifies the album ZIPs in [Backup Library](BACKUPS.md). There is no extra recovery image or parked copy of the library.

## Run a retest

1. Choose **Workstation → Retest Music Library…**. Check the library path, file count, and Inbox destination.
2. Type **RESET FOR RETEST** and choose **Back up & start retest**. MIXIE checks the Inbox copy against the library before starting Auto-Ingest.
3. Open **Workstation → Library retest results** to see the results again. Ordinary Auto-Ingest runs do not repeat the retest summary.

A track marked **Outside current library** has an old destination and no unique matching file in the selected library. MIXIE checks exact file hashes within the current library. A filename match alone cannot establish a successful import. **Unaccounted** means the report could not connect a retest input to an import or a review.

## Terminal commands

Run these from the folder containing the launcher.

| Operation | Command |
| --- | --- |
| Preview | `.venv/bin/python src/mixie_retest.py --preview-full-library` |
| Verify backups and prepare Inbox | `.venv/bin/python src/mixie_retest.py --prepare-full-library 'RESET FOR RETEST'` |
| Start ingest | `.venv/bin/python mixie.py --auto-ingest` |
| Read results | `.venv/bin/python src/mixie_retest.py --retest-results` |

**Restore legacy retest** is for older installations that parked their previous work. Resolve any outstanding legacy restore before starting another retest or retiring previous backups.

## Clear finished albums from an earlier run

Close MIXIE and run the preview from the folder containing the launcher.

```sh
.venv/bin/python mixie.py --cleanup-albums
```

Each **Would clear** line identifies an album folder in a shared delivery. To remove those verified copies from Inbox and staging, run the following command.

```sh
.venv/bin/python mixie.py --cleanup-albums --apply
```

Both commands run offline. Applying cleanup repeats the checks against the current files, the Music Library and the album ZIPs. It also removes matching working copies that earlier runs kept under `.staging-provenance/`. The review queue, library files and backup ZIPs stay in place. Repeat the apply command to resume an interrupted cleanup.

MIXIE keeps a folder if unresolved music shares its files or if it cannot verify ownership. A shared ZIP stays intact until the last album verifies.

## Reading a result

New retests copy sibling albums into separate Inbox folders when an artist folder contains only album directories. This lets MIXIE finish one album while another stays in Review. Each album keeps its disc folders and extras. The results use the original library paths. Older sessions and mixed folders keep their original layout.

To retry the remaining albums, run **Auto-Ingest** with the pending files still in place. Move any diagnostic ZIPs out of the Inbox first. A fresh scan replaces the current review queue.

An old absolute destination can stop matching after the library moves. MIXIE can verify a moved output by a unique checksum from its receipt. It never opens the old path outside the configured library.

**Present without receipt** means the retest input has a single exact copy in the current library, but MIXIE has no import mapping for it. **Ambiguous destination** means more than one file could explain the match. Neither status counts as an import. A track that has no mapping or matching bytes stays **Unaccounted**. A matching title alone is insufficient.
