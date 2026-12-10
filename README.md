# MIXIE

MIXIE is a local-first music ingestion and library management tool for Linux. It identifies recordings, checks album editions, prepares track metadata and artwork, imports verified files into a music library, and keeps independently verifiable archives of the original downloads and finished albums.

The application is written in Python. The root `mixie.py` is the thin launcher, `src/mixie.py` is the ingestion/recovery engine, and `src/mixie_qt.py` opens the native PySide6 workstation. Tests live in `tests/`. The retired `scrubber.py` entrypoint is no longer used.

## Requirements

- Python 3 with the dependencies in `.requirements.txt`
- FFmpeg for audio decoding and validation
- Chromaprint `fpcalc` in `.tools/` for fingerprint extraction
- An AcoustID client key for online identification
- Network access to AcoustID, MusicBrainz and the Cover Art Archive when using automatic identification

## Installation

From the `Scrubber` directory:

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r .requirements.txt

# Optional full-screen interface (once, while online)
.venv/bin/python -m pip install -r .requirements-gui.txt
```

Install FFmpeg separately and place a compatible `fpcalc` executable in `.tools/`. Configure your AcoustID client key using the `ACOUSTID_CLIENT_KEY` environment variable or `~/.config/mixie/acoustid_key` (a regular file with permissions `0600`). Do not commit API keys or credentials.

## Running MIXIE

```sh
.venv/bin/python mixie.py          # Terminal menu
.venv/bin/python mixie.py --gui    # Native Qt Widgets workstation
```

Auto-Ingest shows live album, track, release and backup progress. Review opens in the same desktop window. Choose a release to populate tags, resolve flagged recordings and confirm Apply & verify. Choose **Mark reviewed & next** to save an album to the **Apply All queue** and continue reviewing. Open that list to inspect or remove an album. Choose **Apply All** and confirm once to verify the queue. After verification, both Apply actions clear the finished album from Review and organized staging. MIXIE retires matching Inbox downloads when all albums they supplied have verified. Choose **Workstation → Finish verified backups and cleanup** to finish earlier imports from their receipts. An album that needs attention stays in Review while the others continue. Settings controls release region and clean/explicit preference. Repair Library and DAP Sync are unavailable in the workstation.

The current terminal menu offers:

1. **Ingest Music** — stage Inbox deliveries, identify albums, import verified working copies, and finalize their required archives.
2. **Repair Library** — audit existing library metadata.
3. **Sync Device** — reserved for a future implementation.
4. **Review Pending Albums** — inspect unresolved matches and saved decisions.
5. **Backup Music Library** — optional whole-library ZIP backup, separate from the required per-album archives.
6. **Settings & Personalization** — validated storage folders, theme colors and prompt timeout.
7. **Diagnostics** — quick or full isolated regression tests.
0. **Exit**.

Copy incoming ZIP files, FLACs, MP3s or supported album directories into `Inbox/`. MIXIE preserves unchanged originals until archive-backed cleanup is authorized by the ingestion workflow. It never treats a proposed tag correction as an edit to a downloaded source file.

The main interactive **Ingest Music** action enables cleanup for fully accounted physical deliveries **only after** the import, original-delivery archive, finished-album archive and recovery journal pass verification. An unresolved album within a shared delivery prevents deletion of that delivery; the completed albums can still be archived independently. Do not use your only copy of irreplaceable music as a test input.

## Directory layout

```text
MIXIE-Lab/
├── Music Library/             # Tagged music and album artwork
└── Scrubber/                  # Git repository root
    ├── mixie.py               # Application entry point
    ├── src/                   # Implementation
    ├── tests/                 # Isolated regressions
    ├── docs/                  # Architecture and development notes
    ├── Inbox/                 # Incoming deliveries
    ├── .staging/              # Source-bound working inventory
    ├── .staging-provenance/   # Staging and delivery records
    ├── .backups/
    │   ├── Originals/         # Verified source-delivery archives
    │   └── Library/           # Verified imported-album ZIPs
    └── .venv/                 # Local Python environment
```

Auto-Ingest rebuilds Review from the tracks currently in Inbox and `.staging`. Reopening Review retains current edits and listening decisions. Use **Recheck & import album** to use a saved listening, cover, or purchase choice before starting a fresh run. A ZIP still in Inbox contributes its albums again. An album already in staging can finish after its original download has been cleared. Successful imports get a verified ZIP of the corrected Library album, including its artwork and extras. If the backup fails after import, select the album in Review and choose **Retry album backup**. Use **Backup Library** or **Retest Music Library** for a whole-library backup.

In **Workstation → Settings → Track filenames**, choose the pattern for newly filed tracks. The preview updates as you select a format. The default is **Title**. For two distinct tracks with the same output name on one disc, MIXIE adds each track's verified position, such as `Intro (02).flac` and `Intro (08).flac`. A conflict without distinct positions goes to Review.

Hidden receipts, journals, staging provenance and review records are operational data, not disposable caches. Do not relocate or delete them manually. The default library location is a sibling of `Scrubber` and the default Inbox is under `Scrubber`. Settings can change these destinations, but **do not** move old music or migrate historical absolute-path import receipts.

## Identification and review

MIXIE compares audio fingerprints and durations against recording and release data. Album-wide evidence helps resolve ambiguous recording candidates; conflicting versions or incomplete evidence are queued for review instead of being silently accepted. The review workflow can be postponed and resumed.

Imported files are written from independent working copies. Release-backed metadata and numbering are verified before commit. Missing genre information is not fabricated. Album completion, archive verification and source cleanup are separate checks.

For read-only inspection of albums currently queued for review:

```sh
.venv/bin/python mixie.py --check-pending
```

Add one or more exact queue album names to check just those albums. Quote each name.

```sh
.venv/bin/python mixie.py --check-pending "Chippin' in" 'Welcome to the Internet (From "Inside") - Single'
```

Auto-Ingest can replace populated track Title and Artist fields on working copies when the fingerprint candidates support the same recording labels. The preview shows the old and new values. MIXIE reads each published correction back and records its supporting candidate IDs. A source-organized album can use an agreed credit across several IDs without assigning a recording ID. A different recording version, unrelated lead artist, or disagreement about a guest stays in review. The original delivery archive keeps the source tags.

A separate `--retry-pending` command can retry supported queued albums. Archive-only retries are available from Review Manager or via `--finalize-verified`; this does not require repeating a successful identification.

## Testing

The test runners create isolated workspaces and use synthetic inputs. Tests that replay a personal Deck review capture run only when that optional fixture is available locally. They should not be replaced with test discovery against the live library.

```sh
# Focused offline regression suite
.venv/bin/python -I -B tests/run_quick.py

# Complete isolated regression suite
.venv/bin/python -I -B tests/run_isolated.py
```

Additional instructions are in [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md). The archive and recovery rules are documented in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Safety and limitations

- Verify the Originals and Library archives before removing a source delivery.
- Keep a full original delivery if any of its albums remains unresolved.
- Do not delete import receipts, archive journals or provenance files to bypass a recovery check.
- A successful metadata match does not guarantee that artwork or archival finalization will succeed.
- Device synchronization and automatic migration of existing Music Library/receipt paths are not yet implemented. The Textual interface is an initial interactive shell; its Manual Review editor remains the proven terminal interface for now.

MIXIE is under active development. For large or valuable collections, retain an independent backup outside its working directories.

## Settings and diagnostics

From the Music Manager menu, use **6. Settings & Personalization** to change the Inbox and Music Library directories by dragging an existing folder into the terminal or pasting its absolute path. Paths with spaces and `file://` drops are accepted. A directory change saves to the local, Git-ignored `.mixie-settings.json` and exits MIXIE; restart to apply it to every module. It does **not** copy or remove music from either library. Avoid pointing Inbox to a broad Downloads folder unless you intend MIXIE to inspect its supported files and ZIPs.

Settings also contains editable theme colors (hex `#RRGGBB`) and an interactive Manual Review prompt timeout (5–600 seconds; default 90). If the prompt times out, pending reviews remain saved. The main menu displays the number of pending, staged Manual Review albums. Use **7. Diagnostics** for quick or full isolated regression tests. Use **0. Exit** from the menu; on legacy workflow modes, Settings and Diagnostics appear under 5 and 6 instead.

Resetting the entire music library and selectively cleaning a mixed delivery are separate safety-sensitive features, not actions in this settings patch.
