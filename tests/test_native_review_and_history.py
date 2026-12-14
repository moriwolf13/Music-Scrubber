"""Native editable queue, stale decisions, no stdin, and restartable history."""
import asyncio
import json
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import mixie
import reviewing.decisions as ui
import tag
from support import WorkspaceCase, make_audio, make_cover

try:
    import mixie_gui as gui
except ModuleNotFoundError as exc:
    if exc.name not in ('textual','rich') and not str(exc.name).startswith(('textual.','rich.')):
        raise
    gui = None


@unittest.skipUnless(gui,'Textual is optional for CLI-only installations')
class NativeReviewTests(WorkspaceCase):
    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(gui,'ROOT',self.script))
        self.stack.enter_context(patch.object(mixie,'input',side_effect=AssertionError('native review used stdin')))
        self.stack.enter_context(patch.object(ui,'input',side_effect=AssertionError('native review used stdin')))
        self.stack.enter_context(redirect_stdout(StringIO()))
        self.paths=[]
        for i in (1,2):
            p=self.stage/'Purchase'/f'{i}.flac'
            make_audio(p, album='Shift',title=f'Cut {i}',artist='Crew',albumartist='Crew',
                       tracknumber=f'{i}/2',date='2020',genre='Rock')
            self.paths.append(p)
        self.issue=mixie._album_issue({'album':'Shift','tracks':[tag.read_track_metadata(p) for p in self.paths]})
        self.issue.update(reason='Choose the correct metadata',details={'kind':'identity_release','tracks':[],'releases':[]})
        mixie.save_review_queue([self.issue])

    def test_select_edit_preview_approve_then_separate_apply_gate(self):
        selected, = gui.pending_reviews()
        relative = selected['tracks'][0]
        gui.review_action(selected,'edit-choice','title',relative,'New title','',None)
        text,token=gui.review_action(selected,'preview-choice','','','','',None)
        self.assertIn('New title',text)
        with self.assertRaisesRegex(ValueError,'APPROVE'):
            gui.review_action(selected,'approve-choice','','','','approve',token)
        gui.review_action(selected,'approve-choice','','','','APPROVE',token)
        self.assertEqual([],gui.pending_reviews())
        saved,=gui.pending_reviews(include_reviewed=True)
        self.assertEqual('reviewed',saved['review_status'])
        with self.assertRaisesRegex(ValueError,'APPLY'):
            gui.review_action(saved,'apply-choice','','','','',None)
        with patch.object(mixie,'finalize_reviewed_album',return_value=False) as commit:
            with self.assertRaisesRegex(ValueError,'pending'):
                gui.review_action(saved,'apply-choice','','','','APPLY',None)
            commit.assert_called_once()
        self.assertEqual(1,len(mixie.load_review_queue()))
        self.assertFalse(list(self.library.rglob('*.flac')))

    def test_new_draft_invalidates_prior_approval_preview(self):
        selected,=gui.pending_reviews()
        _,token=gui.review_action(selected,'preview-choice','','','','',None)
        gui.review_action(selected,'edit-choice','genre','','Jazz','',None)
        with self.assertRaisesRegex(ValueError,'current album'):
            gui.review_action(selected,'approve-choice','','','','APPROVE',token)
        self.assertNotEqual('reviewed',mixie.load_review_queue()[0].get('review_status'))

    def test_native_queue_accepts_recorded_deck_size_class(self):
        p=self.script/'.needs_review.json'
        with p.open('a') as f:
            f.write(' '*(33*1024*1024))
        self.assertEqual(['Shift'],[row['album'] for row in gui.pending_reviews()])

    def test_touch_controls_select_and_defer_without_queue_change(self):
        original=(self.script/'.needs_review.json').read_bytes()
        async def run():
            app=gui.MixieGUI()
            async with app.run_test(size=(100,42)) as pilot:
                await app.push_screen(gui.Reviews())
                await pilot.pause()
                self.assertEqual('Shift',app.screen.current()['album'])
                await pilot.click('#defer-choice')
                await pilot.pause()
                self.assertNotIsInstance(app.screen,gui.Reviews)
        asyncio.run(run())
        self.assertEqual(original,(self.script/'.needs_review.json').read_bytes())

    def test_history_reopens_full_and_album_logs(self):
        from mixie_runlog import RunRecorder
        log=RunRecorder(self.script,'ingest')
        log.write_text('exact complete transcript\n')
        log.write_event({'type':'album_start','album':'Shift','album_id':'key'})
        log.write_event({'type':'album_result','album_id':'key','status':'completed'})
        log.close()
        async def run():
            app=gui.MixieGUI()
            async with app.run_test(size=(100,42)) as pilot:
                await app.push_screen(gui.RunHistory())
                await pilot.pause()
                app.screen.query_one('#history-file',gui.Select).value=log.text_path.name
                await pilot.pause()
                self.assertEqual('exact complete transcript\n',app.screen.selection())
                app.screen.query_one('#history-album',gui.Select).value='key'
                await pilot.pause()
                events=[json.loads(line) for line in app.screen.selection().splitlines()]
                self.assertEqual(['album_start','album_result'],[ev['type'] for ev in events])
        asyncio.run(run())
