"""Delivery-wide edition selection, official singles and receipt-safe album purchases."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
import zipfile

from mutagen import File

import lookup
import mixie
import mixie_archive_layout as layout
import mixie_finalizer as finalizer
import mixie_library_merge as merge
import mixie_recording_tags as labels
import sort
import tag
from support import WorkspaceCase, make_audio, make_cover
from test_recording_tag_corrections import snapshot, recording
from test_final_metadata_stabilization import _ProviderCase


class EditionPolicyTests(WorkspaceCase):
    def test_edits_agree_on_output_without_picking_a_recording(self):
        audit = snapshot([recording('a','Good Day','Tally Hall',disambiguation='radio edit'),
                          recording('b','Good Day','Tally Hall',disambiguation='album version')])
        result = labels.supported_labels(audit,'Good Day','Tally Hall','Marvin')
        self.assertEqual(('Good Day',['a','b']),(result['title'],result['ids']))

    def test_song_only_credit_is_preserved_when_edit_labels_are_compatible(self):
        audit = snapshot([recording('a','All Eyes on Me','Bo Burnham',disambiguation='edit')])
        self.assertEqual('All Eyes on Me (Song Only)',labels.supported_labels(
            audit,'All Eyes on Me (Song Only)','Bo Burnham','Inside')['title'])

    def test_named_edit_titles_require_explicit_song_reference_and_audio(self):
        title='“Blue Velvet” Reboot Starring Tom Waits (Suburbia Overture 2024 edit)'
        audit=snapshot([recording('r',title,'Will Wood')])
        self.assertEqual(title,labels.supported_labels(audit,'Suburbia Overture','Will Wood',
                                                      'The Normal Album (2023 Edit)')['title'])
        for source, album in [('Another Song','The Normal Album (2023 Edit)'),('Suburbia Overture','Album')]:
            self.assertIsNone(labels.supported_labels(audit,source,'Will Wood',album))
        live=snapshot([recording('r',title,'Will Wood',disambiguation='live at a theatre')])
        self.assertIsNone(labels.supported_labels(live,'Suburbia Overture','Will Wood','The Normal Album (2023 Edit)'))

    def test_named_edit_precedes_ordinary_title_only_for_the_supplied_edit(self):
        title = 'New Name (Original Song 2024 edit)'
        original = recording('old', 'Original Song', 'Singer')
        edited = recording('new', title, 'Singer')
        for candidates in ([original, edited], [edited, original]):
            audit = snapshot(candidates)
            self.assertEqual(title, labels.supported_labels(audit, 'Original Song', 'Singer',
                                                            'Record (2023 Edit)')['title'])
            self.assertIsNone(labels.supported_labels(audit, 'Original Song', 'Singer', 'Record'))
        another = recording('third', 'Different Name (Original Song 2024 edit)', 'Singer')
        self.assertIsNone(labels.supported_labels(snapshot([original, edited, another]), 'Original Song',
                                                  'Singer', 'Record (2023 Edit)'))

    def test_partial_disc_lists_and_conflicting_totals_do_not_rule_out_an_edition(self):
        entries=[{'id':'partial','medium-list':[{'track-count':10}]},
                 {'id':'conflict','track-count':13,'medium-count':1,'medium-list':[{'track-count':3}]},
                 {'id':'two','medium-count':2,'medium-list':[{'track-count':3},{'track-count':4}]}]
        a=[{'path':str(n),'details':{'release-list':entries},'assessment':{}} for n in range(8)]
        kept,short,_=lookup.delivery_candidates(a,['partial','conflict','two'],'Album')
        self.assertEqual((['partial','conflict'],{'two'}),(kept,short))

    def test_unknown_single_discovery_queries_official_releases_by_type(self):
        result = {'release-list': [{'id':'s','title':'Hello, Stranger','artist-credit-phrase':'Singer'},
                                   {'id':'wrong','title':'Stranger','artist-credit-phrase':'Singer'}]}
        with patch.object(lookup,'_musicbrainz_call',return_value=result) as provider:
            audit = {'assessment':{}, 'existing':{'title':('Hello Stranger',), 'album':('Unknown Album',)}}
            ids = mixie._nominate_named_album_releases('Hello Stranger','Singer',[audit])
        self.assertEqual(['s'],ids)
        self.assertEqual(('single','official'),(provider.call_args.kwargs['primarytype'],provider.call_args.kwargs['status']))

    def test_canonical_parent_prevents_single_filing(self):
        audit=snapshot([recording('r','Dramophone','Caravan Palace')])
        with patch.object(lookup,'get_release_metadata',side_effect=AssertionError('named album must take priority')):
            self.assertIsNone(labels.official_filing(audit,'Dramophone','Caravan Palace','Panic',
                                                     search=lambda *a: ['single']))


class AlbumDeliveryTests(_ProviderCase):
    def setUp(self):
        super().setUp()
        self.log=StringIO()
        self.stack.enter_context(redirect_stdout(self.log))
        self.stack.enter_context(patch.dict(mixie.os.environ,{'MIXIE_GUI_REVIEW':'1','MIXIE_VERBOSE':'1'}))
        self.stack.enter_context(patch.object(mixie,'_catalog_genre_hint',return_value=None))
        self.stack.enter_context(patch.object(mixie,'_nominate_named_album_releases',side_effect=self.named))
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')
        self.cover=make_cover()
        self.names={}
        self.alternatives={}

    def named(self,name,artist,audits):
        return self.names.get((name,artist),[])

    def identify(self,fp,api_key):
        key=fp['fingerprint'].removeprefix('fixture:')
        return [{'score':.99,'recordings':[{'id':v} for v in self.alternatives.get(key,[key])]}]

    def release(self,rid,album,artist,titles,*,kind='Album',date='2024-08-09',status='Official'):
        medium=[]
        for n,title in enumerate(titles,1):
            key=rid+'-'+str(n)
            self.recordings[key]=recording(key,title,artist,**{'release-count':1,
                'release-list':[{'id':rid,'title':album,'track-count':len(titles),'status':status}]})
            medium.append({'id':'track-'+key,'number':str(n),'position':str(n),'title':title,'length':'150',
                           'recording':{'id':key,'title':title,'length':'150'}})
        self.releases[rid]={'id':rid,'title':album,'artist-credit-phrase':artist,'country':'US',
            'status':status,'date':date,'release-group':{'id':rid+'-group','primary-type':kind,'first-release-date':date},
            'medium-count':1,'medium-list':[{'position':'1','track-count':len(medium),'format':'Digital Media','track-list':medium}]}
        self.names.setdefault((album,artist),[]).append(rid)

    def song(self,delivery,filename,album,artist,title,token,position='1/1',*,cover=True):
        folder=self.inbox/delivery
        p=make_audio(folder/filename,album=album,albumartist=artist,artist=artist,title=title,
                     tracknumber=position,genre='Test')
        self.tokens[p.name]=token
        if cover:
            (folder/'cover.png').write_bytes(self.cover['data'])
        return p

    def preview(self):
        sort.sort_inbox()
        album,=tag.group_staged_albums().values()
        plan=mixie.preview_album(album,'DISPOSABLE-OFFLINE-TEST-KEY',auto_mode=True)
        return album,plan

    def ingest(self):
        with patch.object(sys,'argv',['mixie.py']):
            mixie._main('1')

    def test_matching_album_excludes_off_artist_hits_and_rechecks_before_commit(self):
        titles = ['Opening Song', 'Second Song', 'Finale']
        self.release('studio', 'Greatest Hits: Example, Volume Two', 'Band', titles)
        for number, title in enumerate(titles, 1):
            token = f'studio-{number}'
            track = self.releases['studio']['medium-list'][0]['track-list'][number - 1]
            track['artist-credit-phrase'] = 'Band'
            other = f'other-{number}'
            self.recordings[other] = recording(other, 'Another Song', 'Other Band', **{
                'release-count': 19, 'release-list': [
                    {'id': f'other-album-{i}', 'title': 'Other Album'} for i in range(19)]})
            self.alternatives[token] = [other, token]
            self.song('Collection', f'file-{number}.flac', 'Example Volume 2: Greatest Hits',
                      'Band', title, token, f'{number}/3')
        with patch.object(lookup, 'evaluate_release_candidate', side_effect=AssertionError('broad search')):
            album, plan = self.preview()
        self.assertTrue(plan['source_confidence']['recording_sequence'])
        self.assertEqual(['studio'], plan['_label_edition_ids'])
        self.assertEqual(3, len(plan['matched']))
        receipt = mixie.test_album_plan(plan, album, commit=True, auto=True, preserve_staged_backup=False)
        self.assertEqual(3, len(receipt.input_map))
        self.assertEqual(set(titles), {File(p, easy=True)['title'][0] for p in self.library.rglob('*.flac')})
        self.assertTrue(all(File(p, easy=True)['artist'] == ['Band'] for p in self.library.rglob('*.flac')))

    def test_large_regional_catalog_checks_one_official_sequence_before_commit(self):
        titles = ['Opening', 'Second Song', 'Finale']
        self.release('us', 'Highlights', 'Band', titles)
        for track in self.releases['us']['medium-list'][0]['track-list']:
            track['artist-credit-phrase'] = 'Band'
        regional = [dict(id=f'pressing-{i}', country='GB', title='Highlights', status='Official')
                    for i in range(29)]
        for i, title in enumerate(titles, 1):
            token = f'us-{i}'
            local = 'Opneing' if i == 1 else title
            rec = self.recordings[token]
            rec['release-list'][0]['country'] = 'US'
            rec['release-list'].extend(regional)
            rec['release-count'] = 30
            self.song('Collection', f'file-{i}.flac', 'Highlights', 'Band', local, token, f'{i}/3')
        with patch.object(lookup, 'evaluate_release_candidate', side_effect=AssertionError('broad search')):
            album, plan = self.preview()
        self.assertTrue(plan['source_confidence']['recording_sequence'])
        self.assertEqual(['us'], plan['_label_edition_ids'])
        receipt = mixie.test_album_plan(plan, album, commit=True, auto=True, preserve_staged_backup=False)
        self.assertEqual(3, len(receipt.input_map))
        self.assertEqual(set(titles), {File(p, easy=True)['title'][0] for p in self.library.rglob('*.flac')})

    def test_compilation_of_38_songs_avoids_1489_other_release_downloads(self):
        titles=[f'Field Song {i}' for i in range(1,39)]
        album='The Singles (The First Fifty Years)'
        catalog='The Singles: The First Fifty Years'
        self.release('standard',catalog,'ABBA',titles)
        self.names[(album,'ABBA')]=['standard']
        for i in range(1489):
            rec=self.recordings['standard-'+str(i%38+1)]
            appearance={'id':'retail-'+str(i),'title':'Other compilation '+str(i)}
            if i%2==0: appearance['track-count']=12
            rec['release-list'].append(appearance)
            rec['release-count']=len(rec['release-list'])
        for n,title in enumerate(titles,1):
            self.song('Greatest singles',f'file{n:02d}.flac',album,'ABBA',title,f'standard-{n}',f'{n}/38')
        with patch.object(lookup,'evaluate_release_candidate',wraps=lookup.evaluate_release_candidate) as evaluated:
            group,plan=self.preview()
            self.assertEqual(['standard'],[args.args[1] for args in evaluated.call_args_list])
        self.assertEqual(38,len(plan['matched']))
        self.assertEqual(1490,plan['catalog_search']['discovered'])
        self.assertEqual((745,744),(plan['catalog_search']['too_short'],plan['catalog_search']['other_albums']))
        self.assertTrue(all(v.get('verified') for v in plan['identities'].values()))
        receipt=mixie.test_album_plan(plan,group,commit=True,auto=True,preserve_staged_backup=False)
        self.assertEqual(38,len(receipt.input_map))

    def test_official_single_when_parent_unknown_with_two_track_release(self):
        title='The Red Means I Love You'
        self.release('maxi',title,'Madds Buckley',[title,'B side'],kind='Single')
        # No usable catalog recording ID; source title/artist and measured
        # release-track duration together support the official single filing.
        self.alternatives['unknown']=[]
        original=self.song('one song','purchased.flac','Unknown Album','Madds Buckley',title,'unknown')
        group,plan=self.preview()
        self.assertTrue(plan['partial'])
        self.assertEqual(('maxi',2),(plan['source_confidence']['single_release_id'],plan['release_totals']['album_total']))
        receipt=mixie.test_album_plan(plan,group,commit=True,auto=True,preserve_staged_backup=False)
        output=Path(next(iter(receipt.input_map.values()))['destination'])
        row=tag.read_track_metadata(output)
        self.assertEqual((title+' (Single)',),row['album'])
        self.assertEqual({2},tag.get_track_totals(row))
        self.assertEqual(('Unknown Album',),tag.read_track_metadata(original)['album'])
        self.assertIsNone(next(iter(receipt.input_map.values()))['identity'])

    def test_wrong_duration_or_unofficial_single_cannot_claim_unidentified_audio(self):
        title='Quiet Town'
        self.release('single',title,'Singer',[title],kind='Single',status='Promotion')
        self.alternatives['unknown']=[]
        self.song('one','quiet.flac','Unknown Album','Singer',title,'unknown')
        with self.assertRaises((ValueError,RuntimeError)):
            self.preview()
        self.releases['single']['status']='Official'
        self.releases['single']['medium-list'][0]['track-list'][0]['recording']['length']='120000'
        self.clear_caches()
        with self.assertRaises((ValueError,RuntimeError)):
            self.preview()
        self.assertFalse(list(self.library.rglob('*.flac')))

    def test_existing_eponymous_single_can_be_found_with_an_independent_search(self):
        title='The Red Means I Love You'
        self.release('single',title,'Madds Buckley',[title],kind='Single')
        alt=recording('alt',title,'Madds Buckley',**{'release-count':0})
        self.recordings['alt']=alt
        self.recordings['single-1']['release-list']=[]
        self.recordings['single-1']['release-count']=0
        self.alternatives['unknown']=['single-1','alt']
        self.song('purchased','song.flac',title,'Madds Buckley',title,'unknown')
        group,plan=self.preview()
        self.assertEqual('single',plan['source_confidence']['single_release_id'])
        self.assertFalse(plan['partial'])
        receipt = mixie.test_album_plan(plan,group,commit=True,auto=True,preserve_staged_backup=False)
        output = Path(next(iter(receipt.input_map.values()))['destination'])
        self.assertEqual((title+' (Single)',), tag.read_track_metadata(output)['album'])

    def test_two_verified_purchases_and_redelivery_preserve_all_archive_receipts(self):
        self.release('album','Panic','Caravan Palace',['Queens','Maniac','Dramophone','Sydney'])
        layout.activate(self.backup)
        self.song('purchase-one','one.flac','Panic','Caravan Palace','Queens','album-1','1/4')
        self.ingest()
        folder=self.library/'Caravan Palace'/'Panic'
        first=folder/'01 - Queens.flac'
        self.assertTrue(first.exists(),self.log.getvalue())
        old_hash=sort.file_checksum(first)
        before_archives={p:sort.file_checksum(p) for p in self.backup.rglob('*.zip')}
        self.song('purchase-two','two.flac','Panic','Caravan Palace','Dramophone','album-3','3/4')
        self.ingest()
        added=folder/'03 - Dramophone.flac'
        self.assertTrue(added.exists(),self.log.getvalue())
        self.assertEqual(old_hash,sort.file_checksum(first))
        self.assertEqual(set(before_archives),set(self.backup.rglob('*.zip')))
        zip_path, = before_archives
        self.assertNotEqual(before_archives[zip_path], sort.file_checksum(zip_path))
        self.assertEqual(sort.zip_manifest(zip_path)[added.name], sort.file_checksum(added).hex())
        self.assertFalse(layout.audit(self.backup,deep=True)['unbound_zips'])
        self.assertEqual([folder],list(folder.parent.iterdir()))
        snapshot_files=sort.file_manifest(folder)
        self.song('new-delivery','third.flac','Panic','Caravan Palace','Dramophone','album-3','3/4')
        self.ingest()
        self.assertEqual(snapshot_files,sort.file_manifest(folder))
        self.assertEqual((0,1),(len(list((self.backup/'Originals').rglob('*.zip'))),
                                 len(list((self.backup/'Library').rglob('*.zip')))),self.log.getvalue())
        self.assertEqual([],mixie.load_review_queue())
        self.assertFalse(layout.audit(self.backup,deep=True)['unbound_zips'])
        (folder/'unreceipted.txt').write_text('owner edit')
        with self.assertRaisesRegex(RuntimeError,'inventory changed'):
            layout.audit(self.backup,deep=True)

    def test_purchased_song_with_over_a_hundred_appearances_uses_its_named_parent(self):
        self.release('album','Panic','Caravan Palace',['Queens', 'Dramophone', 'Sydney'])
        self.release('single','Dramophone','Caravan Palace',['Dramophone'],kind='Single')
        record = self.recordings['album-2']
        record['release-list'].append({'id':'single', 'title':'Dramophone', 'track-count':1})
        for n in range(120):
            record['release-list'].append({'id':str(n),'title':f'Compilation {n}'})
        record['release-count'] = len(record['release-list'])
        self.song('many','track.flac','Panic','Caravan Palace','Dramophone','album-2','2/3')
        with patch.object(lookup,'evaluate_release_candidate',wraps=lookup.evaluate_release_candidate) as evaluations:
            group, plan = self.preview()
        self.assertEqual(['album'], [call.args[1] for call in evaluations.call_args_list])
        receipt = mixie.test_album_plan(plan,group,commit=True,auto=True,preserve_staged_backup=False)
        output = Path(next(iter(receipt.input_map.values()))['destination'])
        self.assertEqual(self.library/'Caravan Palace'/'Panic'/'02 - Dramophone.flac', output)

    def test_eponymous_song_on_both_official_album_and_single_is_filed_as_single(self):
        title = 'Little Star'
        self.release('album',title,'Singer',[title],kind='Album')
        self.release('single',title,'Singer',[title],kind='Single')
        accepted = self.recordings['album-1']
        accepted['release-list'] += self.recordings['single-1']['release-list']
        accepted['release-count'] = 2
        self.releases['single']['medium-list'][0]['track-list'][0]['recording']['id'] = 'album-1'
        self.song('download','one.flac',title,'Singer',title,'album-1')
        group, plan = self.preview()
        receipt = mixie.test_album_plan(plan,group,commit=True,auto=True,preserve_staged_backup=False)
        output = Path(next(iter(receipt.input_map.values()))['destination'])
        self.assertEqual((title+' (Single)',), tag.read_track_metadata(output)['album'])

    def test_reencoded_purchase_reuses_existing_bytes_and_archives_both_sources(self):
        self.release('album','Panic','Caravan Palace',['Queens','Dramophone','Sydney'])
        layout.activate(self.backup)
        self.song('first','original.flac','Panic','Caravan Palace','Dramophone','album-2','2/3')
        self.ingest()
        folder = self.library/'Caravan Palace'/'Panic'
        existing = folder/'02 - Dramophone.flac'
        before = sort.file_manifest(folder)
        new = self.song('second','smaller-blocks.flac','Panic','Caravan Palace','Dramophone','album-2','2/3')
        variant = new.with_name('reencoded.flac')
        subprocess.run(['ffmpeg','-nostdin','-v','error','-i',str(new),'-map','0:a:0',
                        '-c:a','flac','-frame_size','256','-n',str(variant)],check=True)
        variant.replace(new)
        self.assertFalse(merge.identical_encoded_audio(new,existing))
        self.ingest()
        self.assertEqual(before, sort.file_manifest(folder))
        self.assertFalse(new.exists(), self.log.getvalue())
        self.assertEqual([], mixie.load_review_queue())
        self.assertEqual(0,len(list((self.backup/'Originals').rglob('*.zip'))))
        self.assertFalse(layout.audit(self.backup,deep=True)['unbound_zips'])

    def test_unbound_or_altered_purchase_receipt_cannot_bless_an_added_file(self):
        self.release('album','Panic','Caravan Palace',['Queens','Dramophone','Sydney'])
        layout.activate(self.backup)
        self.song('one','first.flac','Panic','Caravan Palace','Queens','album-1','1/3')
        self.ingest()
        folder = self.library/'Caravan Palace'/'Panic'
        first = sort.file_manifest(folder)
        self.song('two','second.flac','Panic','Caravan Palace','Dramophone','album-2','2/3')
        self.ingest()
        current = sort.file_manifest(folder)
        rows = [row['import_receipt'] for row in finalizer._state()['finalized'].values()]
        imported = next(e for e in rows if any(Path(p).name == '02 - Dramophone.flac' for p in e['receipt']))
        with patch.object(finalizer,'_state',return_value={'finalized':{}}):
            with patch.object(mixie,'_verified_imports',return_value={'entry':imported}):
                self.assertTrue(finalizer._library_snapshot_present(folder,first,current))
            bad = deepcopy(imported)
            next(iter(bad['input_map'].values()))['destination_sha256'] = '0'*64
            with patch.object(mixie,'_verified_imports',return_value={'entry':bad}):
                self.assertFalse(finalizer._library_snapshot_present(folder,first,current))

    def test_same_slot_with_different_audio_is_retained_for_review(self):
        self.release('album','Panic','Caravan Palace',['Queens','Dramophone','Sydney'])
        layout.activate(self.backup)
        self.song('buy1','first.flac','Panic','Caravan Palace','Dramophone','album-2','2/3')
        self.ingest()
        folder=self.library/'Caravan Palace'/'Panic'
        original=sort.file_manifest(folder)
        other=self.song('buy2','other.flac','Panic','Caravan Palace','Dramophone','album-2','2/3')
        data=File(other)
        tags=dict(data)
        tone_path=other.with_name('tone.flac')
        subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','sine=frequency=440:duration=0.15',
                        '-c:a','flac','-n',str(tone_path)],check=True)
        tone=File(tone_path)
        for k,v in tags.items(): tone[k]=v
        tone.save()
        tone_path.replace(other)
        self.ingest()
        self.assertEqual(original,sort.file_manifest(folder))
        self.assertTrue(other.is_file())
        issues=mixie.load_review_queue()
        self.assertEqual(1,len(issues),self.log.getvalue())
        self.assertIn('decoded audio differs',str(issues))

    def test_renamed_edit_applies_only_to_working_copy(self):
        album='The Normal Album (2023 Edit)'
        label='“Blue Velvet” Reboot Starring Tom Waits (Suburbia Overture 2024 edit)'
        self.recordings['ww']=recording('ww',label,'Will Wood',**{'release-count':0})
        p=self.song('source','nine.flac',album,'Will Wood','Suburbia Overture','ww','9/10')
        group,plan=self.preview()
        receipt=mixie.test_album_plan(plan,group,commit=True,auto=True,preserve_staged_backup=False)
        dest=Path(next(iter(receipt.input_map.values()))['destination'])
        self.assertEqual((label,),tag.read_track_metadata(dest)['title'])
        self.assertEqual(('Suburbia Overture',),tag.read_track_metadata(p)['title'])
