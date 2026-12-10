# GUI event bridge and complete run recording (2026-11-24)

## Scope and safety

MIXIE's existing import, fingerprint, MusicBrainz, review, ZIP verification,
source retirement, and CLI control flow remain authoritative. The GUI event
bridge is **advisory presentation output only**. A source tag, preliminary
recording match, verified working copy, verified library receipt, and finished
Originals/Library ZIP are distinct evidence milestones, not interchangeable
approval statuses.

The `mixie.py --gui` child is passed one inherited pipe descriptor through
`MIXIE_EVENT_FD`. `src/mixie_events.py` writes versioned JSON objects to that
pipe. Ordinary `mixie.py` CLI invocations do not set the descriptor and emit no
GUI events. If the GUI event pipe fills, event delivery is best-effort: a lost
event must not interrupt the engine or authorize an import or cleanup.

The GUI uses the existing per-track audit callback, release-evaluation passes,
source metadata snapshots, proposed changes, and *post-publication* metadata
confirmation to maintain its live active-album readout. All original text
output is still captured verbatim as plain UTF-8 with terminal controls
removed. The GUI's scrollback limits do **not** truncate the saved transcript.

## Where reports go

`Scrubber/.mixie_logs/gui-runs/MIXIE_<operation>_<UTC-date>_<id>.txt`

`Scrubber/.mixie_logs/gui-runs/MIXIE_<operation>_<UTC-date>_<id>.events.jsonl`

Both files use owner-only permissions. Nothing is written to Inbox, .staging,
Music Library, or the existing finalization/receipt/review ledgers. The log
folder is excluded from Git. No automatic log retention or cleanup is added;
older logs should be kept or archived until no longer needed.

- **Copy Full Run** copies all currently recorded terminal text, including
  offscreen and collapsed output. It can be used while a run is active.
- **Save Log** exports the current transcript to the Desktop user's Downloads
  directory with exclusive creation (never overwrite an existing export).
- **Copy Album** copies the selected album's structured metadata, track
  changes, and available chronological text. Previous/Next let users inspect
  earlier albums; the event JSONL remains the foundation for durable expanded
  History cards in the next GUI iteration.
- System clipboard support depends on the desktop/terminal. MIXIE tries
  `wl-copy` on Wayland or `xclip` on X11 if installed, and Textual's OSC52
  copy path. Saving a log works even if clipboard integration is blocked.

## Current scope versus later iterations

This patch installs the structured bridge, complete transcript recorder,
current-album readout, event capture, album navigation, and copy/export buttons.
It does **not** replace the existing Manual Review terminal editor with touch
controls, nor implement complete per-album archival inspection after GUI
restart. It does not expand Auto-Ingest's evidence or relax any review rules.
The GUI should be checked on a real Textual 8.2.8 terminal or touchscreen;
the isolated project tests exercise the pure producer, recorder, and transport.

Run from Scrubber:

```
.venv/bin/python -I -B tests/run_quick.py
.venv/bin/python -I -B tests/run_isolated.py
.venv/bin/python mixie.py --gui
```
