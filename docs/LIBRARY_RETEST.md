# Retest the Music Library

A retest runs Auto-Ingest on a copy of the tagged Music Library. It includes the artwork and other files stored alongside the tracks. The library itself supplies the test input.

## Start a retest

1. Choose **Workstation → Retest Music Library…**. The preview shows the track and file counts, the recovery ZIP path, the Inbox destination, and the space available.
2. Type `RESET FOR RETEST` and choose **Back up & start retest**. MIXIE verifies a full-library ZIP and checks the fresh Inbox copy against the library's file checksums. It then sets aside the previous library, Inbox, staging folders, and review queue before starting Auto-Ingest.
3. Open **Workstation → Library retest results** to see which tracks were imported, confirmed as duplicates, sent to Review, or left unaccounted for. The report also identifies failed verification and lists the other files preserved in the snapshot.

## Restore the previous library

Choose **Workstation → Restore previous library & pending work…** to put the previous library, Inbox, staging folders, and review queue back in place. MIXIE keeps the retest outputs in the recovery session. If you changed either storage path after the retest, select its original location in Settings before restoring.

## Terminal commands

Run these from the repository root. The desktop starts Auto-Ingest after preparation. In the terminal, those are separate steps.

| Action | Command |
| --- | --- |
| Preview the retest | `.venv/bin/python src/mixie_retest.py --preview-full-library` |
| Back up and prepare the fresh Inbox | `.venv/bin/python src/mixie_retest.py --prepare-full-library 'RESET FOR RETEST'` |
| Scan the prepared Inbox | `.venv/bin/python mixie.py --auto-ingest` |
| Read the results | `.venv/bin/python src/mixie_retest.py --retest-results` |
| Restore the previous library and pending work | `.venv/bin/python src/mixie_retest.py --restore-full-library 'RESTORE PREVIOUS LIBRARY'` |
