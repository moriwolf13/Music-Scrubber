"""Regressions from the Deck run for mastering, credits, release slots and native review."""
from pathlib import Path
from unittest.mock import patch

import lookup
import mixie_fingerprint_copies as copies
import mixie_manual_edition as editions
import mixie_source_librarian as librarian
import mixie_versions as versions
import review
import sort
from support import WorkspaceCase
from test_recording_tag_corrections import recording, snapshot


class NativeWorkstation(WorkspaceCase):
    def test_remaster_pairs_retain_all_26_slots_on_the_supplied_album(self):
        rows, audits = [], []
        album = 'Reframe (2006) - Original and Remaster'
        for track in range(1,27):
            title = 'Composition '+str((track-1)%13+1)
            actual = title if track<=13 else title+' (remaster)'
            path = self.stage/'Drop'/(actual+'.flac')
            # One vendor file only names the remaster in its filename.
            row = dict(path=path, title=(title if track==15 else actual,), artist=('Rabbit Junk',),
                album=(album,), album_artist=('Rabbit Junk',), track_number=(str(track),),date=('2006',),
                genre=(),disc_number=(),track_total=(),disc_total=())
            rows.append(row)
            audit = snapshot([recording('original',title,'Rabbit Junk'),recording('remaster',title+' (remaster)','Rabbit Junk')])
            audits.append(dict(audit,existing=row,path=path))
        with patch.object(librarian.mixie_cue,'album_tracks',return_value={}):
            plan = librarian.propose_source_album(dict(album=album,tracks=rows),audits,{'provenance':{'owned':True}},
                'inventory',self.stage,allow_preliminary=True,edition_ids=[],selected_cover=dict(mime='image/png',data=b'cover'))
        self.assertEqual(plan['release_totals'],{'disc_total':1,'album_total':26,'track_totals':{'1':26}})
        self.assertEqual(len(set(plan['matched'].values())),26)
        self.assertEqual(plan['source_confidence']['paired_masters'],26)
        self.assertTrue(any(p['field']=='title' and p['value']=='Composition 2 (remaster)' for p in plan['proposals']))

    def test_file_marker_protects_copy_before_dedup_even_with_same_slot_and_audio(self):
        folder=self.stage/'A'
        leaves=['Signal.flac','Signal [2016 Remastered].flac']
        rows={p:dict(path=folder/p,title=('Signal',),artist=('Band',)) for p in leaves}
        self.assertEqual(copies._confirmed_copies(leaves,rows,folder,lambda *_:True,True),[])
        self.assertEqual(len(versions.paired_tracks(rows.values())),2)
        rows[leaves[1]]['title']=('Signal (2020 Remaster)',)
        self.assertFalse(versions.paired_tracks(rows.values()))
        self.assertTrue(versions.effective_title(rows[leaves[1]])[1])

    def test_wrong_recording_or_live_take_still_requires_review(self):
        bad = snapshot([recording('a','Signal','Band'),recording('b','Signal (live)','Band')])
        self.assertFalse(versions.supported_pair(bad,'Signal (remaster)','Band'))
        wrong = snapshot([recording('a','Signal','Band'),recording('b','Other Song','Another Artist')])
        self.assertFalse(versions.supported_pair(wrong,'Signal','Band'))

    def test_manual_edition_assigns_marked_and_unmarked_files_before_fingerprint_id(self):
        rows={name:dict(path=self.stage/name,title=(t,),artist=('Rabbit Junk',))
              for name,t in [('first.flac','Civilized'),('other.flac','Civilized [Remastered 2016]')]}
        tracks=[dict(disc='1',number=str(i),title=t,artist='Rabbit Junk',recording_id='same-song') for i,t in
                enumerate(('Civilized','Civilized (2016 Remaster)'),1)]
        draft=editions.edition_draft({'album':'Reframe'},rows,'revision','release',tracks,{},dict(album_artist='Rabbit Junk'))
        self.assertEqual([draft['tracks'][k]['number'] for k in rows],[1,2])

    def test_case_repair_preserves_guest_and_artist_alias(self):
        details={'artist-credit-phrase':'3Oh!3 feat. Katy Perry','artist-credit':[
            {'name':'3Oh!3','artist':{'id':'band','name':'3OH!3'},'joinphrase':' feat. '},
            {'name':'Katy Perry','artist':{'id':'guest','name':'Katy Perry'}}]}
        self.assertEqual(review._credit(details),'3OH!3 feat. Katy Perry')
        details['artist-credit'][0]['name']='A Different Alias'
        details['artist-credit-phrase']='A Different Alias feat. Katy Perry'
        self.assertEqual(review._credit(details),details['artist-credit-phrase'])
        self.assertEqual(lookup.identify_artist([{'album_artist':[v],'artist':[v]} for v in ('3Oh!3','3OH!3')]),'3Oh!3')

    def test_case_spelling_reuses_existing_folder_without_renaming_it(self):
        existing=self.library/'3Oh!3'
        existing.mkdir()
        self.assertEqual(sort.filing_directory(self.library,'3OH!3'),existing)
        (self.library/'3OH!3').mkdir()
        with self.assertRaisesRegex(ValueError,'Multiple library folders'):
            sort.filing_directory(self.library,'3OH!3')


    def test_pending_review_previews_and_applies_official_credit_with_source_bound_evidence(self):
        import mixie
        import mixie_review_display as display
        import mixie_review_ui as ui
        import tag
        from support import make_audio
        relative = 'Drop/01 - Signal.flac'
        file = make_audio(self.stage/relative, title='Signal', album='WANT', artist='3Oh!3 feat. Guest',
                          albumartist='3Oh!3', tracknumber='1/1', date='2008', genre='Electronic')
        issue = dict(album='WANT',import_name='Drop',tracks=[relative],status='needs_review')
        fingerprint = mixie.review_fingerprint(issue)
        record = recording('song','Signal','3OH!3', **{'artist-credit':[
            {'artist':{'id':'band','name':'3OH!3'}}]})
        issue.update(source_fingerprint=fingerprint,details=dict(kind='manual',source_fingerprint=fingerprint,
            tracks=[dict(snapshot([record]),path=relative)]))
        model = display.model(mixie,issue)
        self.assertEqual(model['source'][relative]['artist'],'3Oh!3 feat. Guest')
        self.assertEqual(model['originals']['album_artist'],'3Oh!3')
        self.assertEqual(model['album']['album_artist'],'3OH!3')
        self.assertEqual(model['tracks'][relative]['values']['artist'],'3OH!3 feat. Guest')
        decision, _ = ui.prepare_approval(mixie,issue,interactive_preview=True)
        self.assertEqual(decision['album_artist'],'3OH!3')
        self.assertEqual(decision['tracks'][relative]['artist'],'3OH!3 feat. Guest')
        self.assertEqual(tag.read_track_metadata(file)['artist'],('3Oh!3 feat. Guest',))
        issue['tag_edits']={'album':{'album_artist':'Chosen band'},'tracks':{relative:{'artist':'Chosen credit'}}}
        chosen, _ = ui.prepare_approval(mixie,issue,interactive_preview=True)
        self.assertEqual((chosen['album_artist'],chosen['tracks'][relative]['artist']),('Chosen band','Chosen credit'))
        issue.pop('tag_edits')
        issue['details']['source_fingerprint']='obsolete'
        self.assertEqual(display.model(mixie,issue)['album']['album_artist'],'3Oh!3')
