"""Album consensus, release selection, progress and verification on disposable FLACs."""
import asyncio
from contextlib import redirect_stdout
from io import StringIO
import shutil
from pathlib import Path
from unittest.mock import patch
import unittest

from mutagen import File

import audio
import mixie
import mixie_finalizer as final
import sort
import tag
from test_final_metadata_stabilization import _ProviderCase
import test_offline_staging as fixtures

try:
    import mixie_gui as gui
except ModuleNotFoundError as error:
    if error.name not in ('textual','rich'):
        raise
    gui=None


class AlbumReviewUpdate(_ProviderCase):
    release = fixtures.StagingIngest.release
    song = fixtures.StagingIngest.song
    named = fixtures.StagingIngest.named
    identify = fixtures.StagingIngest.identify
    ingest = fixtures.StagingIngest.ingest

    def setUp(self):
        super().setUp()
        self.names, self.alternatives = {}, {}
        self.log = StringIO()
        self.stack.enter_context(redirect_stdout(self.log))
        self.stack.enter_context(patch.dict(mixie.os.environ, {'MIXIE_GUI_REVIEW':'1','MIXIE_VERBOSE':'1'}))
        self.stack.enter_context(patch.object(mixie, '_nominate_named_album_releases', side_effect=self.named))
        self.stack.enter_context(patch.object(mixie, '_catalog_genre_hint', return_value=None))
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')
        fixtures.enable_clean_layout(self)

    def test_eleven_unlisted_tracks_from_empty_inbox_commit_modal_tags_then_skip(self):
        titles=[f'Purchase track {i}' for i in range(1,12)]
        for n,title in enumerate(titles,1):
            p=self.song('Vendor','take'+str(n)+'.flac','Unlisted EP','Band',title,'local-'+str(n),str(n))
            a=File(p,easy=True)
            del a['albumartist']
            a['genre']=['Rock' if n<=9 else 'Pop']
            a['date']=['2022-02-03' if n<8 else '2021']
            a['discnumber']=['1/1']
            if n in (1,4,5):
                a['tracktotal']=['10' if n<5 else '11']
            if n==11:
                a['artist']=['Band feat. Guest']
            a.save()
        sort.stage_for_ingest(organize=True)
        shutil.rmtree(self.inbox/'Vendor')
        with patch.object(audio,'identify_audio',return_value=[]):
            self.ingest()
        paths=sorted(self.library.rglob('*.flac'))
        self.assertEqual(len(paths),11,self.log.getvalue())
        for p in paths:
            row=tag.read_track_metadata(p)
            self.assertEqual(row['album_artist'],('Band',))
            self.assertEqual(row['genre'],('Rock',))
            self.assertEqual(row['date'],('2022-02-03',))
            self.assertEqual(tag.get_track_totals(row),{11})
            self.assertEqual(row['disc_number'] + row['disc_total'], ())
            if row['title']==(titles[-1],):
                self.assertEqual(row['artist'],('Band feat. Guest',))
        archived,=final._state()['finalized'].values()
        inventory = sort.zip_manifest(Path(archived['library']['path']))
        inventory.pop(final.MANIFEST_NAME)
        self.assertEqual(inventory,sort.file_manifest(self.library/'Band'/'Unlisted EP'))
        with patch.object(mixie,'preview_album',side_effect=AssertionError('second scan')):
            self.ingest()
        self.assertEqual(11,len(list(self.library.rglob('*.flac'))))
        self.assertFalse(mixie.load_review_queue())

    def test_named_tracklist_reorders_and_rewrites_conflicting_totals_from_real_files(self):
        titles=['Opener','Middle','Closer']
        rid='matched-retail'
        self.release(rid,'Night Drive','Band',titles)
        for n,title in enumerate(titles,1):
            p=self.song('Purchase',f'raw-{n}.flac','Night Drive','Band',title,'local-'+str(n),f'{4-n}/5')
            a=File(p,easy=True)
            a['tracktotal']=['2']
            del a['albumartist']
            a.save()
        with patch.object(audio,'identify_audio',return_value=[]):
            self.ingest()
        rows=[tag.read_track_metadata(p) for p in self.library.rglob('*.flac')]
        self.assertEqual(len(rows),3,self.log.getvalue())
        for row in rows:
            self.assertEqual(int(tag.parse_track_number(row['track_number'])[0]),titles.index(row['title'][0])+1)
            self.assertEqual(tag.get_track_totals(row),{3})
            self.assertEqual(row['date'],('2024-08-09',))
        self.assertFalse(mixie.load_review_queue())

    def test_duplicate_with_two_tagged_positions_gets_one_scan_and_keeps_purchase_archive(self):
        import lookup
        titles = ['Opening','Middle',"I Can't Decide"]
        self.release('parent','Ta-Dah','Scissor Sisters',titles)
        for leaf,position in [("03 - I Can't Decide.flac",'3/3'),("I Can't Decide.flac",'1/3')]:
            self.song('Purchase',leaf,'Ta-Dah','Scissor Sisters',titles[-1],'parent-3',position)
        with (patch.object(lookup,'find_exact_album_releases',return_value=['parent']),
              patch.object(audio,'identify_audio',wraps=audio.identify_audio) as identify):
            self.ingest()
        self.assertEqual(1,identify.call_count,self.log.getvalue())
        paths=list(self.library.rglob('*.flac'))
        self.assertEqual(1,len(paths),self.log.getvalue())
        row=tag.read_track_metadata(paths[0])
        self.assertEqual(tag.parse_track_number(row['track_number'])[0],'03')
        saved,=final._state()['finalized'].values()
        self.assertEqual(2,len([k for k in saved['sources'][0]['stage_hashes'] if k.endswith('.flac')]))

    def test_a_deliberately_repeated_recording_keeps_both_official_positions(self):
        import lookup
        import ingest.fingerprints as copies
        self.release('twice','Live Album','Act',['Refrain','Interlude','Refrain'])
        for leaf,pos in [('03 - Refrain.flac','3/3'),('Refrain.flac','1/3')]:
            self.song('Purchase',leaf,'Live Album','Act','Refrain','twice-3',pos)
        sort.stage_for_ingest(organize=True)
        album,=tag.group_staged_albums().values()
        with patch.object(lookup,'find_exact_album_releases',return_value=['twice']):
            copies.prepare(album,set(),[])
        self.assertEqual(len(album['tracks']),2)
        self.assertEqual(2,len(self.scanned_music()))

    def test_multidisc_review_saves_separate_totals_and_rechecks_every_track(self):
        import reviewing.decisions as ui
        for n in (1,2,3):
            p=self.song('Purchase',f'{n}.flac','Double','Band',f'Song {n}',str(n),
                        str(n if n<3 else 1))
            a=File(p,easy=True)
            a['discnumber']=['1/2' if n<3 else '2/2']
            a['date']=['2022']
            a.save()
        sort.stage_for_ingest(organize=True)
        album,=tag.group_staged_albums().values()
        issue=mixie._album_issue(album)
        issue.update(album='Double',status='needs_review',reason='Set per-disc totals')
        mixie.save_review_queue([issue])
        ui.save_choices(mixie,issue,[issue],[(None,'per_disc_totals','Disc 1: 12; Disc 2: 9')])
        saved,=mixie.load_review_queue()
        decision, plan=ui.prepare_approval(mixie,saved)
        for p,row in decision['tracks'].items():
            self.assertEqual(decision['totals'][p],dict(track_total=(12 if row['disc']==1 else 9),disc_total=2))
        self.assertFalse(plan['numbering_deferred'])

    def test_source_partial_reuses_only_the_same_audio_in_an_occupied_slot(self):
        name, title = 'Hawaii: Part II', 'Murders'
        p=self.song('Download','05 - Murders.flac',name,'Band',title,'local-5','5/11')
        existing=self.library/'Band'/'Hawaii_ Part II (Incomplete, 1 of 11)'/'05 - Murders.flac'
        existing.parent.mkdir(parents=True)
        shutil.copyfile(p,existing)
        tags=File(existing,easy=True)
        tags['comment']=['existing copy']
        tags.save()
        from mutagen.flac import FLAC, Picture
        media = FLAC(existing)
        cover = Picture()
        cover.type, cover.mime, cover.data = 3, self.cover['mime'], self.cover['data']
        media.add_picture(cover)
        media.save()
        current = sort.file_checksum(existing)
        history = {'version': 1, 'entries': {'a'*64: {'receipt': {str(existing): '0'*64}}}}
        mixie._write_state(mixie._state_path('.retired_import_receipts.json'), history)
        with patch.object(audio,'identify_audio',return_value=[]):
            self.ingest()
        self.assertEqual([existing],list(self.library.rglob('*.flac')),self.log.getvalue())
        self.assertFalse(mixie.load_review_queue(),self.log.getvalue())
        self.assertTrue(final._state()['finalized'])
        self.assertEqual(current, sort.file_checksum(existing))
        self.assertEqual(history['entries'], mixie._retired_import_receipts())

    def test_library_revision_rechecks_archived_audio_then_replaces_one_verified_zip(self):
        self.release('band', 'Night', 'Band', ['First', 'Second'])
        for n, title in enumerate(('First','Second'), 1):
            self.song('Download', f'{n}.flac', 'Night', 'Band', title, f'band-{n}', f'{n}/2')
        self.ingest()
        row, = final._state()['finalized'].values()
        library = Path(row['library']['path'])
        original = sort.file_checksum(library)
        track, other = sorted(self.library.rglob('*.flac'))
        metadata = File(track, easy=True)
        metadata['comment'] = ['changed the purchase comment']
        metadata.save()
        final._validate_archives(row, prepare_revisions=True)
        final._validate_archives(row)
        self.assertNotEqual(original, sort.file_checksum(library))
        original = sort.file_checksum(library)
        archive_paths = set(final._root().rglob('*.zip'))
        self.assertEqual({library}, archive_paths)
        self.assertEqual(sort.file_manifest(track.parent),
                         {k:v for k,v in sort.zip_manifest(library).items() if k != final.MANIFEST_NAME})
        metadata = File(other, easy=True)
        metadata['title'] = ['Completely different song title']
        metadata.save()
        with self.assertRaisesRegex(RuntimeError, 'inventory changed.*Second'):
            final._validate_archives(row, prepare_revisions=True)
        self.assertEqual(archive_paths, set(final._root().rglob('*.zip')))
        self.assertEqual(original, sort.file_checksum(library))

    def test_mighty_guest_credit_representative_once_and_distinct_performance_retained(self):
        import ingest.fingerprints as copies
        import ingest.ownership as ownership
        album_name, band = '<I°_°I>', 'Caravan Palace'
        second = self.song('Download', '03 - Mighty.flac', album_name, band, 'Mighty', 'mighty','3/11')
        song = File(second, easy=True)
        song['artist'] = [band+' feat. JFTH']
        song.save()
        for leaf, title, token in [('Mighty (feat JFTH) [4cdd5d12e9].flac', 'Mighty (feat JFTH)', 'mighty'),
                                   ('Mighty (instrumental).flac','Mighty (instrumental)','similar-fp'),
                                   ('Comics.flac','Comics','comics')]:
            self.song('Download', leaf, album_name, band, title, token, '2/11' if token=='comics' else '3/11')
        sort.stage_for_ingest(organize=True)
        album, = tag.group_staged_albums().values()
        with patch.object(ownership, 'same_audio', side_effect=AssertionError('extra decode during grouping')):
            cache = copies.prepare(album, set(), [])
        self.assertEqual(3, len(cache))
        self.assertEqual(3, len(album['tracks']))
        self.assertTrue(any('instrumental' in str(r['path']) for r in album['tracks']))
        self.assertEqual(4, len(list((self.inbox/'Download').rglob('*.flac'))))

    @unittest.skipUnless(gui,'Textual optional')
    def test_recheck_library_file_button_only_retries_the_selected_album(self):
        for name in ('Night','Second'):
            self.release(name, name, 'Band', ['One', 'Two'])
            for n, title in enumerate(('One','Two'), 1):
                self.song(name, f'{name} {n}.flac', name, 'Band', title, f'{name}-{n}', f'{n}/2')
        sort.stage_for_ingest(organize=True)
        issues = []
        for album in tag.group_staged_albums().values():
            issue = dict(mixie._album_issue(album), status='needs_review', reason='Choose the recording.')
            if album['album'] == 'Night':
                issue.update(details={'kind':'library_file','path':'Night/01 - One.flac'},
                             reason='Library file needs verification: Night/01 - One.flac.')
            issues.append(issue)
        mixie.save_review_queue(issues)
        self.stack.enter_context(patch.object(gui,'ROOT',self.script))
        plans = self.stack.enter_context(patch.object(mixie,'preview_album',wraps=mixie.preview_album))
        async def exercise():
            app = gui.MixieGUI()
            async with app.run_test(size=(85,36)) as pilot:
                await app.push_screen(gui.Reviews())
                screen = app.screen
                async def wait_for(check):
                    for _ in range(200):
                        await pilot.pause(.025)
                        if check():
                            return
                    self.fail('File recheck timed out: ' + str(screen.box('desk-notice').content))
                await wait_for(lambda: screen.model and not screen.loading)
                screen.box('review-album').value = next(i for i,r in enumerate(screen.rows) if r['album']=='Night')
                await wait_for(lambda: screen.active['album']=='Night' and not screen.loading)
                self.assertTrue(screen.box('recheck-file').display)
                screen.box('recheck-file').press()
                await wait_for(lambda: not screen.working and screen.active['album']=='Second')
                self.assertFalse(screen.box('recheck-file').display)
        asyncio.run(exercise())
        self.assertEqual(['Night'], [c.args[0]['album'] for c in plans.call_args_list])
        self.assertEqual(['Second'], [i['album'] for i in mixie.load_review_queue()])
        self.assertEqual(2, len(list(self.library.rglob('*.flac'))))

    def test_regrouped_album_commits_current_track_titles_on_fresh_ingest(self):
        import reviewing.decisions as ui
        self.release('r','Night','Band',['One','Two'])
        self.song('Download','01 - One.flac','Night','Band','One','r-1','1/2')
        self.song('Download','another.flac','Night','Band','One','r-1','1/2')
        self.song('Download','02 - Two.flac','Night','Band','Two','r-2','2/2')
        sort.stage_for_ingest(organize=True)
        album, = tag.group_staged_albums().values()
        issue = dict(mixie._album_issue(album), status='needs_review', album='Night', reason='Check the titles.')
        mixie.save_review_queue([issue])
        two, = [p for p in issue['tracks'] if p.endswith('Two.flac')]
        ui.save_choices(mixie, issue, [issue], [(two, 'title', 'My title')])
        self.ingest()
        self.assertEqual([], mixie.load_review_queue(), self.log.getvalue())
        outputs = list(self.library.rglob('*.flac'))
        self.assertCountEqual(['One','Two'], [File(path,easy=True)['title'][0] for path in outputs])

    def test_eponymous_single_suffix_in_source_tags_survives_normalized_folder_name(self):
        name='The Red Means I Love You'
        for rid in ('single-a','single-b'):
            self.release(rid,name,'Madds Buckley',[name],kind='Single')
        self.alternatives['local']=['single-a-1','single-b-1']
        p=self.song('Download','01 - Single.flac',name+' (Single)','Madds Buckley',name,'local','1/1')
        song=File(p,easy=True)
        del song['genre']
        song.save()
        self.ingest()
        outputs=list(self.library.rglob('*.flac'))
        self.assertEqual(1,len(outputs),self.log.getvalue())
        tags=File(outputs[0],easy=True)
        self.assertEqual(tags['title'],[name])
        self.assertEqual(tags['genre'],['Unknown'])
        self.assertFalse(mixie.load_review_queue())

    @unittest.skipUnless(gui,'Textual optional')
    def test_advanced_review_two_presses_finalize_the_same_album_once(self):
        from textual.widgets import Button, Input
        import reviewing.decisions as ui
        for n in (1, 2):
            track = self.song('Purchase', f'{n}.flac', 'Night', 'Band', f'Track {n}', str(n), f'{n}/2')
            meta = File(track, easy=True)
            meta['date'] = ['2020']
            meta.save()
        sort.stage_for_ingest(organize=True)
        album, = tag.group_staged_albums().values()
        issue = dict(mixie._album_issue(album), album='Night', status='needs_review', reason='Check the album')
        mixie.save_review_queue([issue])
        ui.save_choices(mixie, issue, [issue], [(None,'genre','Darkwave')])
        self.stack.enter_context(patch.object(gui,'ROOT',self.script))
        commit = self.stack.enter_context(patch.object(mixie, 'finalize_reviewed_album', wraps=mixie.finalize_reviewed_album))
        async def exercise():
            app = gui.MixieGUI()
            async with app.run_test(size=(85,36)) as pilot:
                await app.push_screen(gui.AdvancedReviews(issue))
                screen = app.screen
                async def wait_until(check):
                    for _ in range(160):
                        await pilot.pause(.025)
                        if check():
                            return
                    self.fail('Advanced review did not reach its expected state.')
                await wait_until(lambda: screen.current() and not screen.working)
                await pilot.pause(.1)
                apply = screen.query_one('#apply-choice', Button)
                apply.press()
                await wait_until(lambda: str(apply.label) == 'Confirm?')
                self.assertFalse(commit.called)
                value = screen.query_one('#review-value', Input)
                value.value = 'An unsaved edit'
                await wait_until(lambda: str(apply.label) != 'Confirm?')
                apply.press()
                await pilot.pause(.1)
                self.assertFalse(commit.called)
                self.assertNotEqual('Confirm?', str(apply.label))
                value.value = ''
                apply.press()
                await wait_until(lambda: str(apply.label) == 'Confirm?')
                apply.press()
                await wait_until(lambda: not screen.rows and not screen.working)
        asyncio.run(exercise())
        commit.assert_called_once()
        self.assertEqual(2, len(list(self.library.rglob('*.flac'))))
        self.assertTrue(final._state()['finalized'])

    @unittest.skipUnless(gui,'Textual optional')
    def test_deck_review_choose_release_preview_apply_then_verify_library_and_archive(self):
        from textual.widgets import Button, Input, Select
        rid=self.identifier('edition')
        self.release(rid,'Night Drive','Band',['First','Second'])
        for n,title in enumerate(('First','Wrong label'),1):
            self.song('Purchase',f'{n}.flac','Night Drive','Band',title,f'{rid}-{n}',f'{n}/2')
        sort.stage_for_ingest(organize=True)
        shutil.rmtree(self.inbox/'Purchase')
        album,=tag.group_staged_albums().values()
        issue=mixie._album_issue(album)
        issue.update(album=album['album'],status='needs_review',reason='Choose the album release')
        issue['source_fingerprint']=mixie.review_fingerprint(issue)
        issue['details']={'kind':'identity_release','tracks':[],'releases':[{'title':'Night Drive','release_id':rid,
            'tracklist_complete':True,'tracklist':[{'title':t,'disc':'1','number':str(n),'recording_id':f'{rid}-{n}'}
                for n,t in enumerate(('First','Second'),1)]}]}
        mixie.save_review_queue([issue])
        self.stack.enter_context(patch.object(gui,'ROOT',self.script))
        async def exercise():
            app=gui.MixieGUI()
            async with app.run_test(size=(85,36)) as pilot:
                await app.push_screen(gui.Reviews())
                screen=app.screen
                async def wait_for(check):
                    for _ in range(120):
                        await pilot.pause(.025)
                        if check(): return
                    self.fail('Review timed out: '+str(screen.box('desk-notice').render())+' '+self.log.getvalue()[-1800:])
                await wait_for(lambda:screen.model and not screen.loading)
                self.assertNotEqual(screen.box('cover-label').content,'Cover missing')
                screen.box('release-box').collapsed=False
                screen.box('edition-select').value=rid
                screen.box('edition-choose').press()
                await wait_for(lambda:screen.model and screen.model['chosen']==rid and not screen.working)
                todo,=screen.flags()
                screen.box('review-track').value=todo
                await wait_for(lambda:screen.path==todo)
                screen.box('edition-target').value=(1,2)
                screen.box('edition-map').press()
                await wait_for(lambda:screen.model and not screen.flags() and not screen.working)
                self.assertEqual(screen.box('tag-title').value,'Second')
                self.assertEqual(screen.box('tag-disc_total').value,'1')
                self.assertTrue(screen.box('tag-disc_number').disabled)
                screen.box('tag-genre').value='Synthpop'
                screen.box('show-native').press()
                await wait_for(lambda:'Wrong label' in str(screen.box('native-tags').content))
                screen.box('desk-preview').press()
                await wait_for(lambda:'Preview verified' in str(screen.box('desk-notice').content))
                screen.box('desk-apply').press()
                await wait_for(lambda:str(screen.box('desk-apply').label) == 'Confirm?')
                self.assertIs(app.screen, screen)
                self.assertFalse(list(self.library.rglob('*.flac')))
                screen.box('tag-genre').value = 'Synth'
                await wait_for(lambda:str(screen.box('desk-apply').label) != 'Confirm?')
                screen.box('tag-genre').value = 'Synthpop'
                screen.box('desk-apply').press()
                await wait_for(lambda:str(screen.box('desk-apply').label) == 'Confirm?')
                screen.box('desk-apply').press()
                await wait_for(lambda:not screen.working and not gui.pending_reviews(include_reviewed=True))
        asyncio.run(exercise())
        result=sorted(self.library.rglob('*.flac'))
        self.assertEqual([File(p,easy=True)['title'][0] for p in result],['First','Second'])
        for p in result:
            a=File(p,easy=True)
            self.assertEqual(a['genre'],['Synthpop'])
            self.assertEqual(a['date'],['2024-08-09'])
            self.assertFalse({'discnumber','disctotal','totaldiscs'} & set(a))
        archived,=final._state()['finalized'].values()
        inventory = sort.zip_manifest(Path(archived['library']['path']))
        inventory.pop(final.MANIFEST_NAME)
        self.assertEqual(inventory,sort.file_manifest(self.library/'Band'/'Night Drive'))

    @unittest.skipUnless(gui,'Textual optional')
    def test_progress_counts_work_once_and_distinguishes_provider_wait(self):
        from textual.widgets import ProgressBar
        async def exercise():
            app=gui.MixieGUI()
            async with app.run_test(size=(80,24)) as pilot:
                app._consume_event(dict(type='run_workload',total=2))
                app._consume_event(dict(type='album_start',album='Album',album_id='a',tracks=[dict(id='x'),dict(id='y')]))
                await pilot.pause()
                app._consume_event(dict(type='track_status',id='x',state='scanning',filename='First.flac',index=1,total=2))
                app._consume_event(dict(type='provider',name='AcoustID',waiting=True))
                self.assertIn('Waiting for AcoustID',app.query_one('#step-label').content)
                self.assertEqual(app._albums['a']['tracks'][0]['state'],'scanning')
                app._consume_event(dict(type='provider',name='AcoustID',waiting=False))
                app._consume_event(dict(type='track_status',id='x',state='candidate_match',index=1,total=2))
                self.assertEqual(app.query_one('#step-meter',ProgressBar).progress,1)
                for state in ('library_verified','cleanup_pending'):
                    app._consume_event(dict(type='album_result',album_id='a',status=state))
                self.assertEqual(app.query_one('#run-meter',ProgressBar).progress,1)
                self.assertFalse(app._album_cards['a'].expanded)
        asyncio.run(exercise())

    def robot_review_fixture(self):
        name, band = '<I°_°I>', 'Caravan Palace'
        titles = ['Lone Digger', 'Comics', 'Mighty', 'Aftermath', 'Wonderland', 'Tattoos', 'Midnight',
                  'Russian', 'Wonda', 'Human Leather Shoes for Crocodile Dandies', 'Lay Down']
        self.release('robot', name, band, titles)
        for n, title in enumerate(titles,1):
            src = self.song('Purchase', f'{n:02} - {title}.flac', name, band, title, f'robot-{n}', f'{n}/11')
            song = File(src, easy=True)
            song['date'] = ['2015']
            if n == 3:
                song['artist'] = [band+' feat. JFTH']
            song.save()
        extra = self.song('Purchase','Mighty (feat JFTH) [4cdd5d12e9].flac', name, band,
                          'Mighty (feat JFTH)','robot-3','3/11')
        extra_tags=File(extra,easy=True); extra_tags['date']=['2015']; extra_tags.save()
        sort.stage_for_ingest(organize=True)
        shutil.rmtree(self.inbox/'Purchase')
        album, = tag.group_staged_albums().values()
        issue = dict(mixie._album_issue(album), status='needs_review', reason='Two recording versions need review.')
        fp = mixie.review_fingerprint(issue)
        audits = []
        for p in issue['tracks']:
            if p.endswith('Lone Digger.flac') or p.endswith('Aftermath.flac'):
                instrumental = p.endswith('Lone Digger.flac')
                title = 'Lone Digger (instrumental)' if instrumental else 'Aftermath (mix)'
                audits.append(dict(path=p,review_reason='The scan also found '+title+'.',assessment={'candidates':[
                    dict(status='verified',details={'title':title,'artist-credit-phrase':band})]}))
        issue.update(source_fingerprint=fp, details=dict(kind='recording_review',source_fingerprint=fp,tracks=audits))
        mixie.save_review_queue([issue])
        self.stack.enter_context(patch.object(gui,'ROOT',self.script))
        return issue, extra.name

    @unittest.skipUnless(gui,'Textual optional')
    def test_review_groups_mighty_carries_guest_and_listening_choices_then_verifies_eleven_with_empty_inbox(self):
        import reviewing.decisions as ui
        from mixie_staging import records
        issue, extra = self.robot_review_fixture()
        guest = next(p for p in issue['tracks'] if p.endswith(extra))
        ui.save_choices(mixie,issue,[issue],[(guest,'artist','Caravan Palace feat. JFTH')])
        def action(row, op, value=None, rev=None, token=None):
            return gui.review_action(row,op,None,None,value,None,token,revision=rev)
        pick = self.root/'chosen.png'
        pick.write_bytes(self.cover['data'])
        ui.save_artwork_file(mixie, issue, [issue], pick)
        before, _ = action(issue,'desk-view')
        self.assertEqual({Path(p).name for p in before['collisions'][0]['paths']},{extra,'03 - Mighty.flac'})
        with self.assertRaisesRegex(ValueError, 'Lone Digger|Aftermath'):
            action(issue,'preview-choice',rev=before['revision'])
        action(issue,'group-copies',rev=before['revision'])
        updated, = mixie.load_review_queue()
        self.assertEqual(len(updated['tracks']),11)
        self.assertFalse(list(self.script.rglob('prior-copies-*')))
        self.assertFalse(list(self.library.rglob('*.flac')))
        self.assertEqual(updated['artwork_decision'],issue['artwork_decision'])
        kept = next(p for p in updated['tracks'] if 'Mighty' in p)
        self.assertEqual(updated['tag_edits']['tracks'][kept]['artist'],'Caravan Palace feat. JFTH')
        self.assertEqual(2,len(records()[issue['import_name']]['tracks'][Path(kept).name]))
        model,_=action(updated,'desk-view')
        self.assertFalse(model['collisions'])
        pending=[p for p,info in model['tracks'].items() if info['reason'] and not info['resolved']]
        self.assertEqual({'01 - Lone Digger.flac','04 - Aftermath.flac'}, {Path(p).name for p in pending})
        edits=[(p,'title',model['tracks'][p]['values']['title']) for p in pending]
        action(updated,'form-edit',edits,rev=model['revision'])
        with self.assertRaisesRegex(ValueError,'another window'):
            action(updated,'confirm-apply',rev=model['revision'],token='old')
        model,_=action(updated,'desk-view')
        _,token=action(updated,'preview-choice',rev=model['revision'])
        self.assertFalse(list(self.library.rglob('*.flac')))
        with self.assertRaisesRegex(ValueError,'preview changed'):
            action(updated,'confirm-apply',rev=model['revision'],token='wrong-token')
        result,_=action(updated,'confirm-apply',rev=model['revision'],token=token)
        self.assertIn('verified',result)
        self.assertFalse(mixie.load_review_queue())
        files=list(self.library.rglob('*.flac'))
        self.assertEqual(11,len(files))
        self.assertEqual(1,len([p for p in files if 'Mighty' in p.name]))
        for path in files:
            data=tag.read_track_metadata(path)
            self.assertEqual(data['disc_number']+data['disc_total'],())
            self.assertEqual(tag.get_track_totals(data),{11})
        self.assertTrue(list(self.script.rglob('*.zip')))

    @unittest.skipUnless(gui,'Textual optional')
    def test_conflicting_duplicate_edits_keep_every_staged_file_and_its_review(self):
        import reviewing.decisions as ui
        issue, extra=self.robot_review_fixture()
        a,b=[p for p in issue['tracks'] if 'Mighty' in p]
        ui.save_choices(mixie, issue, [issue],[(a,'title','My first title'),(b,'title','My second title')])
        before=sort.file_manifest(self.stage/issue['import_name'])
        with self.assertRaisesRegex(ValueError,'Different saved title'):
            gui.review_action(issue,'group-copies',None,None,None,None,None)
        self.assertEqual(before,sort.file_manifest(self.stage/issue['import_name']))
        self.assertEqual(mixie.load_review_queue()[0]['tag_edits'],issue['tag_edits'])

    @unittest.skipUnless(gui,'Textual optional')
    def test_missing_original_encoding_is_kept_outside_the_working_album(self):
        import mixie_staging as staging
        issue, extra = self.robot_review_fixture()
        plan = staging.records()[issue['import_name']]
        originals = [leaf for leaf in plan['tracks'] if 'Mighty' in leaf]
        for leaf in originals:
            source, member = plan['origins'][leaf].split('/', 1)
            record = sort.staging_provenance(source, verify_payload=False)
            (sort.delivery_folder(record) / member).unlink()
        gui.review_action(issue,'group-copies',None,None,None,None,None)
        new, = mixie.load_review_queue()
        self.assertEqual(11,len(new['tracks']))
        recovery, = self.script.rglob('prior-copies-*')
        self.assertEqual(plan['payload_hashes'],sort.file_manifest(recovery))
        self.assertFalse(recovery.is_relative_to(self.stage))
        self.assertEqual(self.backup/'Recovery', recovery.parent)
