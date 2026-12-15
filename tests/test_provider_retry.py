"""One bounded end-of-run pass for interrupted online checks."""
from pathlib import Path
import os
import sys
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError, URLError

import audio
import lookup
import mixie
import mixie_events
import mixie_finalizer
from test_staged_completion import StagedFixture


class ProviderCooldownTests(TestCase):
    def test_long_retry_after_does_not_block_or_hammer_acoustid(self):
        limit = HTTPError('https://invalid', 429, 'Busy', {'Retry-After': '3600'}, None)
        fingerprint = {'duration': 200, 'fingerprint': 'SYNTHETIC'}
        with (patch.object(audio, '_last_acoustid_request', None),
              patch.object(audio, '_acoustid_cooldown_until', 0),
              patch.object(audio.time, 'sleep') as sleep,
              patch.object(audio, 'urlopen', side_effect=limit) as opened):
            with self.assertRaises(HTTPError):
                audio.identify_audio(fingerprint, 'test')
            with self.assertRaisesRegex(URLError, 'cooldown'):
                audio.identify_audio(fingerprint, 'test')
            sleep.assert_not_called()
            opened.assert_called_once()


class ProviderRetryTests(StagedFixture):
    def run_events(self):
        self.events = []
        with mixie_events.observe(self.events.append):
            self.ingest()
        summaries = [e for e in self.events if e['type'] == 'run_summary']
        self.assertTrue(summaries, self.log.getvalue()[-850:])
        return summaries[-1]

    def test_delayed_retry_uses_normal_verification_backup_and_cleanup(self):
        self.stage_inputs('Alpha', 'Beta')
        original = mixie.preview_album
        order = []

        def preview(album, *args, **kwargs):
            order.append(album['album'])
            if len(order) == 1:
                raise mixie.ProviderUnavailable(dict(reason='Offline'))
            return original(album, *args, **kwargs)

        with patch.object(mixie, 'preview_album', side_effect=preview):
            result = self.run_events()
        self.assertEqual(3, len(order), self.log.getvalue())
        self.assertEqual(order[0], order[-1])
        self.assertNotEqual(order[0], order[1])
        self.assertEqual(1, result['provider_recovered'])
        self.assertEqual(0, result['provider_waiting'])
        self.assertEqual(0, result['needs_review'])
        self.assertEqual([], mixie.load_review_queue())
        self.assertEqual(2, len(mixie_finalizer._state()['finalized']))
        self.assertFalse(list(self.stage.iterdir()))
        self.assertEqual(4, len(list(self.library.rglob('*.flac'))))

    def test_outage_is_counted_once_and_survives_for_the_next_run(self):
        self.stage_inputs('Offline')
        with patch.object(mixie, 'preview_album', side_effect=TimeoutError('temporary')) as called:
            result = self.run_events()
        self.assertEqual(2, called.call_count)
        self.assertEqual((1, 1, 0, 0), tuple(result[k] for k in (
            'provider_retried', 'provider_waiting', 'provider_recovered', 'needs_review')))
        issue, = mixie.load_review_queue()
        self.assertEqual('provider_unavailable', issue['details']['kind'])
        with patch.object(sys, 'argv', ['mixie.py', '--queue-status']):
            mixie.main()
        self.assertIn('awaiting provider | Offline | 2 tracks', self.log.getvalue())
        self.assertEqual(2, len(list(self.stage.rglob('*.flac'))))
        self.assertFalse(list(self.library.rglob('*.flac')))
        self.ingest()
        self.assertEqual([], mixie.load_review_queue())

    def test_pending_lookups_have_a_separate_queue_and_do_not_inflate_progress(self):
        import mixie_native_worker as worker
        import mixie_workstation as desk
        from PySide6.QtWidgets import QApplication
        from gui.window import Window
        self.stage_inputs('First', 'Second')
        with patch.object(mixie, 'preview_album', side_effect=TimeoutError()) as called:
            summary = self.run_events()
        self.assertEqual(4, called.call_count)
        self.assertEqual(2, summary['provider_waiting'])
        self.assertEqual(0, summary['needs_review'])
        with patch.object(desk, 'ROOT', self.script):
            rows = worker.queue()
        self.assertEqual(2, len(rows))
        self.assertTrue(all(row['provider_waiting'] and not row['ready'] for row in rows))
        self.stack.enter_context(patch.dict(os.environ, QT_QPA_PLATFORM='offscreen'))
        app = QApplication.instance() or QApplication([])
        window = Window()
        self.addCleanup(window.close)
        window.sync.watch.stop()
        window.review.populate(rows)
        self.assertEqual('Needs review (0)', window.review.scope.itemText(0))
        self.assertEqual('Awaiting provider (2)', window.review.scope.itemText(2))
        display = window.ingest
        for event in self.events:
            display.ingest_event(event)
            if event.get('status') == 'provider_deferred':
                self.assertEqual(0, display.totalbar.value())
            if event['type'] == 'provider_retry':
                self.assertFalse(display.in_backup)
                self.assertIn('Retrying', display.overall.text())
        self.assertEqual((2, 2), (display.totalbar.value(), display.totalbar.maximum()))
        self.assertIn('2 awaiting provider', display.overall.text())
        app.processEvents()

    def test_saved_edit_during_the_first_pass_blocks_automatic_retry(self):
        self.stage_inputs('Alpha', 'Beta')
        original = mixie.preview_album
        def preview(album, *args, **kwargs):
            if not mixie.load_review_queue():
                raise TimeoutError()
            issue, = mixie.load_review_queue()
            issue['manual_fields'] = {'genre': 'Jazz'}
            mixie.save_review_queue([issue])
            return original(album, *args, **kwargs)
        with patch.object(mixie, 'preview_album', side_effect=preview) as called:
            result = self.run_events()
        self.assertEqual(2, called.call_count)
        self.assertEqual(0, result['provider_retried'])
        issue, = mixie.load_review_queue()
        self.assertEqual({'genre': 'Jazz'}, issue['manual_fields'])
        self.assertEqual(1, result['needs_review'])

    def test_retry_can_result_in_a_real_review(self):
        self.stage_inputs('Choices')
        with patch.object(mixie, 'preview_album', side_effect=[TimeoutError(), ValueError('Check credits')]):
            result = self.run_events()
        self.assertEqual(1, result['needs_review'])
        self.assertEqual(0, result['provider_waiting'])
        issue, = mixie.load_review_queue()
        self.assertEqual('Check credits', issue['reason'])

    def test_permanent_failures_and_interrupted_publication_are_not_replayed(self):
        self.stage_inputs('Permanent')
        for error in (ValueError('Ambiguous'), HTTPError('https://invalid', 403, 'Forbidden', {}, None)):
            with patch.object(mixie, 'preview_album', side_effect=error) as called:
                self.assertEqual(0, self.run_events()['provider_retried'])
            self.assertEqual(1, called.call_count)
        with patch.object(mixie, 'test_album_plan', side_effect=TimeoutError()) as publish:
            self.assertEqual(0, self.run_events()['provider_retried'])
        self.assertEqual(1, publish.call_count)

    def test_changed_staging_during_wait_cannot_be_published(self):
        self.stage_inputs('Alpha', 'Beta')
        paths = []
        original = mixie.preview_album

        def preview(album, *args, **kwargs):
            if not paths:
                paths.append(Path(album['tracks'][0]['path']))
                raise TimeoutError()
            paths[0].write_bytes(b'changed')
            return original(album, *args, **kwargs)

        with patch.object(mixie, 'preview_album', side_effect=preview) as called:
            result = self.run_events()
        self.assertEqual(2, called.call_count)
        self.assertEqual((0, 1), (result['provider_retried'], result['needs_review']))
        self.assertEqual(b'changed', paths[0].read_bytes())

    def test_retry_reuses_identification_and_repeats_only_missing_hydration(self):
        self.stage_inputs('Test')
        attempts = []

        def fetch(recording):
            attempts.append(recording)
            if len(attempts) == 1:
                raise TimeoutError('temporary')
            return self.recordings[recording]

        with patch.object(lookup, 'get_recording_details', side_effect=fetch):
            result = self.run_events()
        self.assertEqual(1, result['provider_recovered'], self.log.getvalue())
        self.assertEqual(2, audio.fingerprint_audio.call_count)
        self.assertEqual(2, audio.identify_audio.call_count)
        self.assertEqual(3, len(attempts))
        self.assertEqual(attempts[0], attempts[-1])
        self.assertFalse(mixie.load_review_queue())
