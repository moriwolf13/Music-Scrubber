from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import patch

from backups.singles import verified_members
import mixie
import mixie_finalizer as final
import mixie_manual_edition as editions
import mixie_release_ownership as owners
import mixie_review_session as sessions
import mixie_review_ui as ui
import mixie_staging as staging
import sort
import tag
from support import WorkspaceCase, make_audio, make_cover
import test_offline_staging as previous


class CrossRelease(previous.StagingIngest):
    def setUp(self):
        super().setUp()
        previous.enable_clean_layout(self)

    def songs(self, full, standalone):
        self.release('album','Full','Artist',['Tune','Second'])
        self.release('single','Tune (Single)','Artist',['Tune'])
        if full:
            self.song('Album drop','a.flac','Full','Artist','Tune','album-1','1/2')
            self.song('Album drop','b.flac','Full','Artist','Second','album-2','2/2')
        if standalone:
            self.song('Single drop','s.flac','Tune (Single)','Artist','Tune','album-1','1/1')

    def test_both_drops_archive_every_source_and_use_album(self):
        self.songs(True,True)
        visited=[]
        original=mixie.preview_album
        def preview(album,*args,**opts):
            visited.append(album['album'])
            return original(album,*args,**opts)
        with patch.object(mixie,'preview_album',side_effect=preview):
            self.ingest()
        self.assertEqual(visited,['Full'],self.log.getvalue())
        self.assertEqual(2,len(list(self.library.rglob('*.flac'))),self.log.getvalue())
        records=list(final._state()['finalized'].values())
        self.assertTrue(records)
        self.assertEqual(2,len(records[0]['sources']))
        final._validate_archives(records[0])

    def test_album_then_single_reuses_verified_output_without_lookup(self):
        self.songs(True,False)
        self.ingest()
        self.songs(False,True)
        with patch.object(mixie,'preview_album',side_effect=AssertionError('duplicate reached the provider')):
            self.ingest()
        self.assertEqual(2,len(list(self.library.rglob('*.flac'))),self.log.getvalue())
        self.assertFalse(list(self.stage.iterdir()),self.log.getvalue())
        for row in final._state()['finalized'].values():
            final._validate_archives(row)

    def test_legacy_single_leaves_library_only_when_album_audio_is_confirmed(self):
        single=self.library/'Artist'/'Tune (Single)'
        album=self.library/'Artist'/'Full'
        sp=make_audio(single/'01.flac',album='Tune (Single)',title='Tune',artist='Artist')
        (single/'cover.jpg').write_bytes(self.cover['data'])
        ap=make_audio(album/'01.flac',album='Full',title='Tune',artist='Artist')
        make_audio(album/'02.flac',album='Full',title='Other',artist='Artist')
        old=sort.file_manifest(single)
        owners.consolidate_library()
        self.assertFalse(single.exists(),self.log.getvalue())
        self.assertEqual(verified_members(single), old)
        self.assertFalse(list((self.script / '.mixie_state').rglob('*.flac')))
        self.assertFalse(list((self.library / '.mixie-pending-superseded-singles').rglob('*')))
        self.assertTrue((self.backup / 'Library/Artist/Tune (Single).zip').is_file())
        self.assertTrue(ap.is_file())
        owners.consolidate_library()
        ap.unlink()
        with self.assertRaises(ValueError):
            verified_members(single)

    def test_single_first_then_album_preserves_old_archive_verification(self):
        self.release('s','Tune (Single)','Artist',['Tune'])
        self.song('Single first','s.flac','Tune (Single)','Artist','Tune','s-1','1/1')
        self.ingest()
        previous_rows=list(final._state()['finalized'].values())
        self.assertTrue(previous_rows,self.log.getvalue())
        self.songs(True,False)
        self.ingest()
        self.assertEqual(2,len(list(self.library.rglob('*.flac'))),self.log.getvalue())
        for row in previous_rows:
            final._validate_archives(row)

    def test_single_number_and_real_album_number_group_before_online_scan(self):
        self.release('s','Touch-Tone Telephone (Single)','Lemon Demon',['Touch-Tone Telephone'])
        self.song('Drop 1','1.flac','Touch-Tone Telephone (Single)','Lemon Demon','Touch-Tone Telephone','s-1','1/1')
        self.song('Drop 2','6.flac','Touch-Tone Telephone (Single)','Lemon Demon','Touch‐Tone Telephone','s-1','6/12')
        visited=[]
        def stop(album,*a,**kw):
            visited.append(len(album['tracks']))
            raise ValueError('Fixture ends at first online lookup')
        with patch.object(mixie,'preview_album',side_effect=stop):
            self.ingest()
        self.assertEqual([1],visited,self.log.getvalue())

    def test_missing_duplicate_working_file_refreshed_from_present_audio_only(self):
        for n,pos in [('a','1/1'),('b','9/12')]:
            self.song(n,n+'.flac',"Charlie's Inferno - Single",'Artist',"Charlie’s Inferno",'song-1',pos)
        sort.stage_for_ingest(organize=True)
        name,=staging.records()
        old=staging.records()[name]
        removed=next(iter(old['tracks']))
        (self.stage/name/removed).unlink()
        owners.reconcile_missing_copies([])
        new=staging.records()[name]
        self.assertEqual(1,len(new['tracks']))
        self.assertEqual(staging._audio_origins(old),staging._audio_origins(new))
        self.assertFalse((self.stage/name/removed).exists())

    def test_b_side_and_alternate_title_stay(self):
        self.songs(True,True)
        self.song('Single drop','b.flac','Tune (Single)','Artist','B-side','alt-id','2/2')
        sort.stage_for_ingest(organize=True)
        albums=tag.group_staged_albums()
        self.assertFalse(owners.fold_staged(albums,[]))
        self.assertEqual(2,len(albums))

    def test_b_side_stays_on_single_shared_a_side_lives_only_on_album_and_both_archives_verify(self):
        self.release('single','Tune (Single)','Artist',['Tune','B-side'])
        self.song('Maxi','a.flac','Tune (Single)','Artist','Tune','single-1','1/2')
        self.song('Maxi','side.flac','Tune (Single)','Artist','B-side','single-2','2/2')
        self.ingest()
        first, = final._state()['finalized'].values()
        single_folder = next((self.library/'Artist').iterdir())
        old_tracks = list(single_folder.glob('*.flac'))
        prior = {p: p.read_bytes() for p in old_tracks}
        self.assertEqual(2,len(old_tracks), self.log.getvalue())
        self.release('album','Full','Artist',['Tune','Second'])
        self.song('LP','album-a.flac','Full','Artist','Tune','album-1','1/2')
        self.song('LP','album-b.flac','Full','Artist','Second','album-2','2/2')
        self.ingest()
        remains = [tag.read_track_metadata(p)['title'][0] for p in single_folder.glob('*.flac')]
        self.assertEqual(['B-side'],remains,self.log.getvalue())
        self.assertEqual(3,len(list(self.library.rglob('*.flac'))))
        for row in final._state()['finalized'].values():
            final._validate_archives(row)
        a = next(p for p in old_tracks if not p.exists())
        self.assertIn(a.name, verified_members(single_folder))
        self.assertFalse(list((self.script / '.mixie_state').rglob('*.flac')))
        a.write_bytes(prior[a])
        owners.consolidate_library()
        self.assertFalse(a.exists())
        final._validate_archives(first)
        album_track = next(p for p in (self.library/'Artist'/'Full').glob('*.flac')
                           if tag.read_track_metadata(p)['title'][0]=='Tune')
        album_track.unlink()
        with self.assertRaises((ValueError,RuntimeError)):
            final._validate_archives(first)

    def test_same_named_alternate_audio_and_unmarked_single(self):
        import subprocess
        from mutagen import File
        full = self.library/'Artist'/'LP'
        source = make_audio(full/'01.flac',title='Tune',artist='Artist',album='LP')
        make_audio(full/'02.flac',title='Other',artist='Artist',album='LP')
        single_folder = self.library/'Artist'/'Tune'
        take = single_folder/'A.flac'
        single_folder.mkdir()
        subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i',
                        'sine=frequency=941:duration=0.15',str(take)],check=True)
        handle = File(take,easy=True)
        handle['title'],handle['artist'],handle['album'] = ['Tune'],['Artist'],['Tune']
        handle.save()
        owners.consolidate_library()
        self.assertTrue(take.is_file())
        take.write_bytes(source.read_bytes())
        owners.consolidate_library()
        self.assertFalse(single_folder.exists())
        self.assertTrue(source.is_file())


    def test_review_picker_applies_selected_release_and_archives_real_working_files(self):
        from importlib.util import find_spec
        if find_spec('textual') is None:
            self.skipTest('This frontend integration test needs the optional Textual interface.')
        import mixie_gui as gui
        rid = self.identifier('owner-selected release')
        self.release(rid,'Chosen Album','Band',['One','Two'])
        self.song('Hand picked','one.flac','Mystery','Band','One',rid+'-1','1/2')
        self.song('Hand picked','two.flac','Mystery','Band','Working title',rid+'-2','2/2')
        sort.stage_for_ingest(organize=True)
        album, = tag.group_staged_albums().values()
        issue = dict(mixie._album_issue(album),status='needs_review',reason='Unmatched release')
        issue['source_fingerprint'] = mixie.review_fingerprint(issue)
        mixie.save_review_queue([issue])
        def action(code,**kw):
            return gui.review_action(mixie.load_review_queue()[0],code,None,kw.get('scope'),kw.get('value'),
                                     kw.get('confirmation'),kw.get('token'))
        action('edition-choose',value='https://musicbrainz.org/release/'+rid)
        source = next(p for p in issue['tracks'] if p.endswith('two.flac'))
        action('edition-map',scope=source,value=(rid,(1,2)))
        _,token = action('preview-choice')
        action('approve-choice',confirmation='APPROVE',token=token)
        self.assertFalse(list(self.library.rglob('*.flac')))
        action('apply-choice',confirmation='APPLY')
        self.assertEqual([],mixie.load_review_queue(),self.log.getvalue())
        done = list((self.library/'Band'/'Chosen Album').glob('*.flac'))
        self.assertEqual({'One','Two'},{tag.read_track_metadata(p)['title'][0] for p in done},self.log.getvalue())
        committed, = final._state()['finalized'].values()
        final._validate_archives(committed)
        self.assertEqual(rid,committed['import_receipt']['evidence']['edition']['selected'])

    def test_explicit_edition_ids_keep_same_album_labels_separate(self):
        from mutagen import File
        for label,ident in [('a','11111111-1111-4111-8111-111111111111'),('b','22222222-2222-4222-8222-222222222222')]:
            for n,title in enumerate(['Tune','Other'],1):
                p=self.song('Delivery '+label,f'{n}.flac','Same title','Artist',title,'rec'+str(n),f'{n}/2')
                item=File(p,easy=True);item['musicbrainz_albumid']=[ident];item.save()
        sort.stage_for_ingest(organize=True)
        groups=tag.group_staged_albums()
        self.assertEqual([2,2],sorted(len(a['tracks']) for a in groups.values()))
        self.assertTrue(all(len({r['local_release_id'][0] for r in a['tracks']})==1 for a in groups.values()))

    def test_same_recordings_and_title_on_two_explicit_confirmed_pressings_stay_separate(self):
        from mutagen import File
        a,b = self.identifier('US'),self.identifier('JP')
        titles = ['Opening','Finale']
        for rid in (a,b):
            self.release(rid,'Shared Title','Artist',titles)
        self.releases[b]['country'] = 'JP'
        for n,title in enumerate(titles,1):
            shared = f'{a}-{n}'
            record = self.recordings[shared]
            record['release-list'].append({'id':b,'title':'Shared Title','track-count':2,'status':'Official'})
            record['release-count']=2
            ref = self.releases[b]['medium-list'][0]['track-list'][n-1]['recording']
            ref['id']=shared
            for label,rid in (('US',a),('JP',b)):
                track=self.song(label,f'{label}{n}.flac','Shared Title','Artist',title,shared,f'{n}/2')
                metadata=File(track,easy=True)
                metadata['musicbrainz_albumid']=[rid]
                metadata.save()
        with patch.object(mixie,'preview_album',wraps=mixie.preview_album) as scans:
            self.ingest()
        self.assertEqual(2,scans.call_count,self.log.getvalue())
        folders=list((self.library/'Artist').iterdir())
        self.assertEqual([2,2],sorted(len(list(folder.glob('*.flac'))) for folder in folders),self.log.getvalue())
        records=list(final._state()['finalized'].values())
        self.assertEqual({a,b},{r['import_receipt']['evidence']['edition']['selected'] for r in records})
        for receipt in records:
            final._validate_archives(receipt)

    def test_duplicate_edition_after_import_and_genuine_deluxe_share_a_library_without_collisions(self):
        from mutagen import File
        standard = self.identifier('standard')
        deluxe = self.identifier('deluxe')
        self.release(standard,'Same Album','Artist',['Tune','Second'])
        self.release(deluxe,'Same Album','Artist',['Tune','Second','Bonus'])

        def drop(label,release,titles):
            for number,title in enumerate(titles,1):
                p = self.song(label,f'{label}-{number}.flac','Same Album','Artist',title,
                              f'{release}-{number}',f'{number}/{len(titles)}')
                tagged = File(p,easy=True)
                tagged['musicbrainz_albumid'] = [release]
                tagged.save()

        drop('First',standard,['Tune','Second'])
        self.ingest()
        first = self.library/'Artist'/'Same Album'
        self.assertEqual(2,len(list(first.glob('*.flac'))),self.log.getvalue())
        before = sort.file_manifest(first)
        drop('Again',standard,['Tune','Second'])
        self.ingest()
        self.assertEqual(before,sort.file_manifest(first),self.log.getvalue())
        self.assertEqual([first],list(first.parent.iterdir()),self.log.getvalue())
        self.assertFalse(mixie.load_review_queue(),self.log.getvalue())
        drop('Deluxe',deluxe,['Tune','Second','Bonus'])
        self.ingest()
        folders = [p for p in first.parent.iterdir() if p.is_dir()]
        self.assertEqual([2,3],sorted(len(list(p.glob('*.flac'))) for p in folders),self.log.getvalue())
        self.assertEqual(before,sort.file_manifest(first))
        self.assertFalse(mixie.load_review_queue(),self.log.getvalue())
        self.assertFalse(list(self.stage.iterdir()),self.log.getvalue())
        finalized = list(final._state()['finalized'].values())
        self.assertEqual(3,len(finalized),self.log.getvalue())
        for item in finalized:
            final._validate_archives(item)



class ReviewEdition(WorkspaceCase):
    ID='11111111-1111-4111-8111-111111111111'

    def evidence(self):
        one=make_audio(self.stage/'Review'/'one.flac',title='One',artist='Singer',album='Title',date='2000')
        two=make_audio(self.stage/'Review'/'two.flac',title='Old name',artist='Singer',album='Title',date='2000')
        issue=dict(album='Title',import_name='Review',tracks=['Review/one.flac','Review/two.flac'],status='needs_review')
        fp=mixie.review_fingerprint(issue)
        remote=[dict(disc='1',number=str(i),title=t,recording_id='recording-'+str(i)) for i,t in enumerate(('One','New name'),1)]
        issue.update(source_fingerprint=fp,details=dict(kind='identity_release',source_fingerprint=fp,
            releases=[dict(release_id=self.ID,title='Title',country='US',date='2000',tracklist=remote,tracklist_complete=True)],
            tracks=[]))
        return issue

    def test_previous_verified_receipt_keeps_its_proofs_and_drops_old_candidate_diagnostics(self):
        issue=self.evidence()
        files=issue['tracks']
        release=issue['details']['releases'][0]
        release.update(status='complete',matched={'[1,1]':files[0],'[1,2]':files[1]})
        mapping={p:{'identity':{'recording_id':'recording-'+str(n)}} for n,p in enumerate(files,1)}
        receipt={'evidence':{'provenance':'independently_verified','identity_release':issue['details']},
                 'input_map':mapping,'receipt':{'verified-file':'checked-digest'}}
        pinned=deepcopy(receipt['receipt'])
        self.assertTrue(sessions.trim_import_details(receipt))
        self.assertNotIn('identity_release',receipt['evidence'])
        self.assertEqual([self.ID],receipt['evidence']['edition']['ids'])
        self.assertEqual(pinned,receipt['receipt'])
        self.assertFalse(sessions.trim_import_details(receipt))

    def test_map_choose_preview_approve_and_stale_sources(self):
        issue=self.evidence()
        issues=[issue]
        with patch.object(editions.lookup,'get_release_metadata',return_value={'release_id':self.ID,'album':'Title','album_artist':'Singer','date':'2000'}):
            editions.choose(mixie,issue,issues,self.ID)
        with self.assertRaisesRegex(ValueError,'Map every'):
            ui.prepare_approval(mixie,issue)
        editions.choose(mixie,issue,issues,self.ID,relative='Review/two.flac',position=(1,2))
        decision,plan=ui.prepare_approval(mixie,issue)
        self.assertEqual(self.ID,decision['release_id'])
        self.assertEqual('New name',decision['tracks']['Review/two.flac']['title'])
        self.assertEqual(2,len(plan['matched']))
        self.assertEqual('draft',mixie.load_review_queue()[0]['interpretation']['status'])
        (self.stage/'Review/two.flac').write_bytes(b'changed')
        with self.assertRaisesRegex(ValueError,'changed'):
            editions.choose(mixie,issue,issues,self.ID,relative='Review/two.flac',position=(1,2))

    def test_fresh_queue_discards_previous_approvals_and_rotates(self):
        issue=self.evidence()
        issue['tag_edits']={'album':{'genre':'Rock'}}
        issue['details']['extra']='x'*100000
        other=dict(import_name='Gone',album='Gone',tracks=['Gone/track.flac'],status='needs_review')
        mixie.save_review_queue([issue,other])
        self.assertEqual([issue,other],mixie.load_review_queue())
        self.assertLess((self.script/'.needs_review.json').stat().st_size,10000)
        (self.script/'.retired_reviews.json').write_text('{"version":1,"issues":[]}')
        for index in range(3):
            with sessions.session(self.script):
                sessions.current_choices(mixie)
                print('Run',index)
        self.assertEqual([],mixie.load_review_queue())
        self.assertFalse((self.script/'.retired_reviews.json').exists())
        self.assertEqual(2,len(list((self.script/'.mixie_logs').glob('MIXIE_ingest_*.log'))))
