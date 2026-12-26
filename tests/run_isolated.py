"""Run allowlisted source and regression tests in a disposable offline workspace."""
from pathlib import Path
import os
import signal
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone


SOURCE_FILES = (
    "archive.py",
    "audio.py",
    "backups/__init__.py",
    "backups/artist_folders.py",
    "backups/coverage.py",
    "backups/library.py",
    "backups/migration.py",
    "backups/retention.py",
    "backups/retirement.py",
    "backups/singles.py",
    "backups/storage.py",
    "constants.py",
    "gui/__init__.py",
    "gui/cards.py",
    "gui/ingest.py",
    "gui/progress.py",
    "gui/review.py",
    "gui/storage.py",
    "gui/sync.py",
    "gui/widgets.py",
    "gui/window.py",
    "ingest/__init__.py",
    "ingest/album_cleanup.py",
    "ingest/loose_cleanup.py",
    "ingest/album_match.py",
    "ingest/artist_folders.py",
    "ingest/cleanup.py",
    "ingest/compact.py",
    "ingest/discovery.py",
    "ingest/duplicates.py",
    "ingest/edition_match.py",
    "ingest/finalize_staging.py",
    "ingest/fingerprints.py",
    "ingest/library_copies.py",
    "ingest/ownership.py",
    "ingest/pairing.py",
    "ingest/plan.py",
    "ingest/records.py",
    "ingest/staging_extras.py",
    "ingest/publish.py",
    "ingest/source_sequence.py",
    "ingest/workflow.py",
    "lookup.py",
    "media/__init__.py",
    "media/copies.py",
    "media/streams.py",
    "providers/__init__.py",
    "providers/acoustid.py",
    "providers/covers.py",
    "providers/musicbrainz.py",
    "mixie.py",
    "mixie_album_defaults.py",
    "mixie_album_purchase.py",
    "mixie_archive_layout.py",
    "mixie_artwork.py",
    "mixie_config.py",
    "mixie_cue.py",
    "mixie_delivery_context.py",
    "mixie_edition_labels.py",
    "mixie_events.py",
    "mixie_finalizer.py",
    "mixie_full_retest.py",
    "mixie_legacy_snapshots.py",
    "mixie_library_merge.py",
    "mixie_native_worker.py",
    "mixie_partial_folders.py",
    "mixie_progress.py",
    "mixie_recording_tags.py",
    "mixie_retest.py",
    "mixie_retest_report.py",
    "mixie_runlog.py",
    "mixie_settings.py",
    "mixie_shared_originals.py",
    "mixie_source_librarian.py",
    "mixie_staging.py",
    "mixie_tag_sequence.py",
    "mixie_terminal.py",
    "mixie_versions.py",
    "mixie_workstation.py",
    "review.py",
    "reviewing/__init__.py",
    "reviewing/decisions.py",
    "reviewing/display.py",
    "reviewing/edition.py",
    "reviewing/questions.py",
    "reviewing/session.py",
    "reviewing/terminal.py",
    "sort.py",
    "sync/__init__.py",
    "sync/cli.py",
    "sync/credits.py",
    "sync/devices.py",
    "sync/files.py",
    "sync/loudness.py",
    "sync/music.py",
    "sync/planner.py",
    "sync/snapshots.py",
    "sync/transfer.py",
    "tag.py",
)

# These old interfaces only exist for regression tests. The installed app uses Qt.
LEGACY_INTERFACES = (
    "mixie_gui.py",
    "mixie_gui_presentation.py",
    "mixie_review_web.py",
    "mixie_review_console.py",
    "review_desk.html",
    "review_desk.css",
    "review_desk.js",
)

LEGACY_TESTS = (
    "mixie_auto_ingest_integration_test.py", "mixie_inbox_purge_test.py",
)


def copy_source(path, destination):
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(f'Allowlisted source is not an independent regular file: {path.name}')
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, destination)


def child_deadline():
    return max(240, min(900, int(os.environ.get('MIXIE_TEST_TIMEOUT', 240))))


def run_child(command, script, environment):
    with subprocess.Popen(command, cwd=script, env=environment,
                          stdin=subprocess.DEVNULL, start_new_session=True) as child:
        try:
            return child.wait(timeout=child_deadline())
        except subprocess.TimeoutExpired:
            # A killed test must not leave its ffmpeg running in the background.
            try:
                os.killpg(child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            child.wait()
            print(f'  ✗ Regression suite exceeded the {child_deadline()}-second safety limit; '
                  'see flushed active phase/test and watchdog stacks in the detailed log.', flush=True)
            return 124


def preserve_log(source, detailed):
    if not detailed.is_file() or detailed.is_symlink():
        print('  ✗ No regular detailed test log was produced; diagnostic setup failed.', flush=True)
        return False
    logs = source / '.mixie_logs'
    if logs.is_symlink():
        raise RuntimeError('Unsafe diagnostic directory')
    logs.mkdir(exist_ok=True)
    destination = logs / ('regression-' + datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S-%f') + '.log')
    shutil.copyfile(detailed, destination)
    for old in sorted((p for p in logs.glob('regression-*.log') if p.is_file() and not p.is_symlink()), reverse=True)[2:]:
        old.unlink(missing_ok=True)
    print('  Detailed diagnostic log:', destination, flush=True)
    return True


def run():
    started = time.monotonic()
    source = Path(__file__).resolve().parents[1]
    print(f'  Preparing disposable offline regression workspace ({child_deadline()}s child deadline).', flush=True)
    # Ignore an inherited TMPDIR: test payloads must never be created in live data.
    with tempfile.TemporaryDirectory(prefix="mixie-v11-isolated-", dir="/tmp") as temporary:
        root = Path(temporary).resolve()
        if root.parent != Path("/tmp").resolve():
            raise RuntimeError("Disposable test root was not independently verified.")
        script = root / "MIXIE-Lab" / "Scrubber"
        script.mkdir(parents=True)
        implementation = script / "src"
        implementation.mkdir()
        for name in SOURCE_FILES:
            copy_source(source / "src" / name, implementation / name)
        copy_source(source / "mixie.py", script / "mixie.py")
        for name in LEGACY_INTERFACES:
            copy_source(source / "tests" / "legacy" / name, implementation / name)
        for name in LEGACY_TESTS:
            copy_source(source / "tests" / "legacy" / name, script / name)
        tests = script / "tests"
        tests.mkdir()
        for path in (source / "tests").glob("*.py"):
            copy_source(path, tests / path.name)
        # Copy the bundled catalog fixture and the optional local provider replay.
        for name in ("review_evidence_20261123.json", "deck_queue_tracks_20261124.json.gz"):
            fixture = source / "tests" / "fixtures" / name
            if fixture.is_file() and not fixture.is_symlink():
                fixture_target = tests / "fixtures"
                fixture_target.mkdir(exist_ok=True)
                copy_source(fixture, fixture_target / name)
        home = root / "home"
        home.mkdir()
        detailed = root / 'regression-details.log'
        detailed.write_text('START child bootstrap (stack watchdog armed before guard/discovery)\n',
                            encoding='utf-8')
        print('  Live diagnostic log:', detailed, flush=True)
        print('  Starting child; flushed starts, 5s heartbeats, 15s blocked-phase stacks.', flush=True)
        environment = {
            'MIXIE_ISOLATED_DETAIL_LOG': str(detailed),
            "PATH": os.defpath,
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "TMPDIR": str(root),
            "PYTHONDONTWRITEBYTECODE": "1",
            "MIXIE_ISOLATED_TESTS": str(root),
            "ACOUSTID_CLIENT_KEY": "DISPOSABLE-OFFLINE-TEST-KEY",
        }
        # Arm the C-level watchdog before imports: discovery and guard setup can
        # block too. Its repeating dumps survive the parent's deadline kill.
        bootstrap = '''import faulthandler, os, signal, sys, traceback
trace = open(os.environ['MIXIE_ISOLATED_DETAIL_LOG'], 'a', encoding='utf-8', buffering=1)
faulthandler.enable(file=trace)
faulthandler.register(signal.SIGUSR1, file=trace, all_threads=True)
faulthandler.dump_traceback_later(15, repeat=True, file=trace)
guard_stats = None
try:
    trace.write('START importing / installing safety guard\\n')
    print('  Diagnostic child PID:', os.getpid(), '(SIGUSR1 dumps stacks)', flush=True)
    sys.path[:0] = ['tests', 'src', '.']
    import support
    guard_stats = support.install_guard(profile='--profile' in sys.argv[1:])
    trace.write('START importing presentation runner\\n')
    import pretty_runner
    exit_code = pretty_runner.main(watchdog=True)
except BaseException:
    traceback.print_exc(file=trace)
    raise
finally:
    if guard_stats is not None:
        trace.write('AUDIT PROFILE (explicit hook timing): ' + repr(guard_stats) + '\\n')
    faulthandler.cancel_dump_traceback_later()
    faulthandler.unregister(signal.SIGUSR1)
    trace.close()
sys.exit(exit_code)
'''
        exit_code = run_child(
            [sys.executable, '-I', '-B', '-c', bootstrap, *sys.argv[1:]], script, environment)
        # Copy verbose test details out before deleting disposable workspace.
        if not preserve_log(source, detailed):
            exit_code = exit_code or 1
        print(f'  Isolated runner wall time: {time.monotonic() - started:.3f}s', flush=True)
        return exit_code


if __name__ == "__main__":
    raise SystemExit(run())
