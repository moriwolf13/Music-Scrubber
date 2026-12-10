# Library Retest (verified snapshots)

Library Retest has two modes. In both modes, a **full SHA-256-verified Music
Library ZIP** is published under `.backups/Library`, every file in the existing
library is inventoried and rechecked, and the old library **and import history**
are retained in a dated recovery folder outside `.backups`. No original archive
receipt is required to protect the present library. The reset will not proceed
with pending reviews, staged files, incomplete finalization, or insufficient
storage. An interrupted reset is blocked until explicit recovery.

## Default: original downloads already in Inbox

Place the original downloaded ZIPs, folders or tracks in your configured Inbox
**before** using Library Retest. The preview checks their files without changing
them. On confirmation the original Inbox data remains untouched, while the prior
Music Library is parked intact and runtime import receipts are reset. This mode
allows a genuine retest of identification and tagging. It does not attempt to
recreate downloads from the cleaned library.

Commands:

```bash
.venv/bin/python src/mixie_retest.py --preview-existing-inbox
.venv/bin/python src/mixie_retest.py --prepare-existing-inbox 'RESET FOR RETEST'
```

## Alternative: test using tagged library copies

In the GUI, check **Use tagged Library copies** to select this fallback. It
requires an empty Inbox. The original library is backed up and verified in the
same way, but copies of *already processed* music are placed into Inbox. This
can test GUI workflow but cannot test untagged original identification.

```bash
.venv/bin/python src/mixie_retest.py --preview-library
.venv/bin/python src/mixie_retest.py --prepare-library 'RESET FOR RETEST'
```

## Historical strict original archive restoration

The previous mode is retained for libraries with a full modern finalization
ledger. It requires every original physical delivery to verify; this mode is
**not** needed for the two library-protected options above.

```bash
.venv/bin/python src/mixie_retest.py --preview
.venv/bin/python src/mixie_retest.py --prepare 'RESET FOR RETEST'
```

Recovery from an interrupted reset (only when the transaction marker exists):

```bash
.venv/bin/python src/mixie_retest.py --undo-interrupted 'UNDO INTERRUPTED RETEST'
```

Never manually remove the recovery marker or prior library. After a successful
reset, previous library + receipts live in `.mixie-retest-sessions/`; the
verified full-library ZIP lives in `.backups/Library/FullLibrary-*.zip`. Existing
Originals and Library album ZIPs are never deleted by Retest.
