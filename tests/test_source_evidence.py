"""Read-back regressions for the three disagreements in the Deck preview."""
from copy import deepcopy
from io import StringIO
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import patch
import json
import sys
import uuid

from mutagen import File
from mutagen.flac import FLAC

import lookup
import mixie
import mixie_album_purchase as purchase
import mixie_archive_layout as layout
import mixie_cue as cue
import mixie_finalizer as finalizer
import mixie_recording_tags as labels
import mixie_source_librarian as librarian
import sort
import tag
from support import WorkspaceCase, make_audio
import test_album_delivery_policy as delivery
from test_final_metadata_stabilization import _ProviderCase
from test_recording_tag_corrections import snapshot, recording


class NamesAndCounts(WorkspaceCase):
    def test_subtitle_is_ordinary_text_but_language_part_and_version_are_material(self):
        short = 'Outliars & Hyppocrates'
        self.assertTrue(labels.same_song_label(short,'Outliars and Hyppocrates: a fun fact about apples'))
        for ending in ('Live in Ohio', 'Instrumental', 'Part Two', 'radio edit','2024', 'French version'):
            self.assertFalse(labels.same_song_label(short,short+': '+ending),ending)
        self.assertFalse(labels.same_song_label('Hello','Hello: Stranger'))
        self.assertFalse(labels.same_song_label('???','***'))
        self.assertFalse(labels.same_song_label('A Real Song: First Name','A Real Song: Another Name'))
        with_ids=snapshot([recording('a','Outliars and Hyppocrates: a fun fact about apples','Will Wood'),
                           recording('b',short,'Will Wood')])
        self.assertEqual(short, labels.supported_labels(with_ids,short,'Will Wood','Record')['title'])

    def test_named_tracklist_without_cues_explains_only_an_anchored_title_conflict(self):
        files = ['First Song', 'Second Song', 'Third Song']
        tracks, audits, catalog = [], [], []
        for n, title in enumerate(files, 1):
            path = self.stage / (title+'.flac')
            tracks.append({'path':path, 'title':(title,)})
            artist = 'Guest' if n == 3 else 'Band'
            audits.append(dict(snapshot([recording(str(n),title,artist)]), path=path))
            catalog.append({'disc':'1','number':str(n),'title':title,'recording_id':str(n)})
        album = {'album':'A Compilation','tracks':tracks}
        report = {'release_id':'edition','tracklist':catalog}
        info = {'status':'Official','album_artist':'Various Artists','album':album['album'],'release_id':'edition'}
        with patch.object(lookup,'get_release_metadata',return_value=info):
            self.assertIsNone(librarian.named_sequence_conflict(album,audits,[report]))
            audits[-1] = dict(snapshot([recording('other','Fourth Song','Guest')]), path=tracks[-1]['path'])
            problem = librarian.named_sequence_conflict(album,audits,[report])
            self.assertIn('Third Song.flac: disc 1, track 3',problem)
            self.assertIn('Fourth Song by Guest',problem)
            catalog[1]['recording_id'] = 'alternative'
            self.assertIsNone(librarian.named_sequence_conflict(album,audits,[report]))

    def test_indexed_capacities_keep_larger_multidisc_missing_and_inconsistent_results(self):
        ids=[str(uuid.uuid4()) for _ in range(6)]
        results=[{'id':ids[0],'track-count':12}, {'id':ids[1],'medium-count':2,
                 'medium-list':[{'track-count':21},{'track-count':17}]},
                 {'id':ids[2],'track-count':99},{'id':ids[3],'track-count':4,'medium-count':1,'medium-list':[{'track-count':42}]},
                 {'id':ids[4],'medium-count':2,'medium-list':[{'track-count':17}]}]
        with patch.object(lookup,'_musicbrainz_call',return_value={'release-list':results}):
            self.assertEqual((ids[1:],ids[:1]),lookup.filter_release_ids_by_audio_track_count(ids,38,minimum_only=True))

    def test_image_cue_repeated_ref_and_changed_sheet_never_make_numbering_evidence(self):
        root=self.stage/'release'
        root.mkdir()
        for name in ('First Song','Second Song'):
            (root/(name+'.flac')).write_bytes(b'audio placeholder')
        sheet=root/'album.cue'
        sheet.write_text('PERFORMER "Solo"\nTITLE "Record"\nFILE "disc.wav" WAVE\nTRACK 01 AUDIO\nTITLE "First Song"\nTRACK 02 AUDIO\nTITLE "Second Song"\n')
        album={'album':'Record','tracks':[{'path':p} for p in sorted(root.glob('*.flac'))]}
        manifest={'import_name':'release','provenance':{'ok':True},'payload_hashes':sort.file_manifest(root)}
        self.assertEqual({},cue.album_tracks(album,manifest,root))
        sheet.write_text('changed')
        with self.assertRaisesRegex(ValueError,'changed after staging'):
            cue.album_tracks(album,manifest,root)


class DeckEvidenceTests(_ProviderCase):
    # Use the same controllable provider/normal application entry points as the delivery suite.
    named=delivery.AlbumDeliveryTests.named
    identify=delivery.AlbumDeliveryTests.identify
    release=delivery.AlbumDeliveryTests.release
    song=delivery.AlbumDeliveryTests.song
    preview=delivery.AlbumDeliveryTests.preview
    ingest=delivery.AlbumDeliveryTests.ingest

    def setUp(self):
        super().setUp()
        self.names, self.alternatives = {}, {}
        self.log = StringIO()
        self.stack.enter_context(redirect_stdout(self.log))
        self.stack.enter_context(patch.dict(mixie.os.environ,{'MIXIE_GUI_REVIEW':'1','MIXIE_VERBOSE':'1'}))
        self.stack.enter_context(patch.object(mixie,'_nominate_named_album_releases',side_effect=self.named))
        self.stack.enter_context(patch.object(mixie,'_catalog_genre_hint',return_value=None))
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')

    def ripped(self, discs, *, name='The Singles (The First Fifty Years)', artist='ABBA', patch_tags=False):
        files=[]
        for d,titles in enumerate(discs,1):
            lines=['PERFORMER "'+artist+'"','TITLE "'+name+'"']
            for n,title in enumerate(titles,1):
                token='rip'+str(len(files)+1)
                self.recordings[token]=recording(token,title,artist,**{'release-count':0})
                p=self.song('Rip',title+'.flac',name,artist,title,token,f'{n}/{len(titles)}')
                if patch_tags:
                    h=FLAC(p)
                    h.pop('artist',None)
                    h['title']=[title,title]
                    h['tracknumber']='1'
                    h['tracktotal']='99'
                    if len(files)==1: del h['title']
                    h.save()
                files.append(p)
                lines.extend([f'FILE "{n:02d} - {title}.wav" WAVE',f'  TRACK {n:02d} AUDIO',
                              f'    TITLE "{title}"', f'    PERFORMER "{artist}"','    INDEX 01 00:00:00'])
            c=self.inbox/'Rip'/'Extras'/'ripper project'/f'CD {d}'/'disc.cue'
            c.parent.mkdir(parents=True)
            c.write_text('\n'.join(lines)+'\n')
        return files

    def test_two_flattened_discs_repair_missing_and_duplicated_labels_and_positions(self):
        discs=[['Quiet North','Quiet South'],['Busy East','Busy West']]
        files=self.ripped(discs,patch_tags=True)
        source=sort.file_manifest(self.inbox/'Rip')
        group,plan=self.preview()
        self.assertEqual((4,2),(plan['source_confidence']['cue_tracks'],plan['release_totals']['disc_total']))
        receipt=mixie.test_album_plan(plan,group,auto=True,commit=True,preserve_staged_backup=False)
        for i,p in enumerate(files):
            track=next(v for k,v in receipt.input_map.items() if k.endswith('/'+p.name))
            meta=tag.read_track_metadata(Path(track['destination']))
            self.assertEqual((p.stem,), meta['title'])
            self.assertEqual(('ABBA',),meta['artist'])
            self.assertEqual(i//2+1,tag.parse_disc_number(meta['disc_number'])[0])
            self.assertEqual(i%2+1,int(tag.parse_track_number(meta['track_number'])[0]))
            self.assertEqual({2},tag.get_track_totals(meta))
            self.assertIsNone(track['identity'])
        self.assertEqual(source,sort.file_manifest(self.inbox/'Rip'))
        self.assertTrue(receipt.evidence['source_label_repairs'])

    def test_whole_38_file_rip_exposes_wrong_song_after_three_named_editions(self):
        album='The Singles (The First Fifty Years)'
        titles=[f'Fixture Song {i}' for i in range(1,38)]+['No Doubt About It']
        self.ripped([titles[:21],titles[21:]],name=album)
        for n in range(10,38):
            row=self.recordings['rip'+str(n)]
            unknown=deepcopy(row)
            unknown['id']='other'+str(n)
            self.recordings[unknown['id']]=unknown
            self.alternatives['rip'+str(n)]=[row['id'],unknown['id']]
        contradictory=self.recordings['rip38']
        contradictory['title']='When You Danced With Me'
        keep=['named'+str(i) for i in range(68)]
        self.names[(album,'ABBA')]=keep[:3]
        nominations=[{'id':key,'title':album} for key in keep]
        nominations += [{'id':'other-edition'+str(i),'title':'A different compilation '+str(i)} for i in range(1422)]
        self.recordings['rip1'].update({'release-count':len(nominations),'release-list':nominations})
        def candidate(audits, release_id, **kw):
            return {'release_id':release_id,'status':'partial','matched':{},'tracklist':[],
                    'errors':[],'missing':[],'review':[a['path'] for a in audits],'reasons':['empty_release_tracklist']}
        before=sort.file_manifest(self.inbox/'Rip')
        with patch.object(lookup,'evaluate_release_candidate',side_effect=candidate) as evaluated:
            with self.assertRaisesRegex(ValueError,'No Doubt About It.*disc 2, track 17.*When You Danced With Me'):
                self.preview()
        self.assertEqual(3,evaluated.call_count,self.log.getvalue())
        self.assertIn('68 candidate editions',self.log.getvalue())
        self.assertEqual(before,sort.file_manifest(self.inbox/'Rip'))
        self.assertFalse(list(self.library.rglob('*.flac')))

    def test_subtitle_and_named_edit_coexist_on_the_same_ten_track_album(self):
        album='The Normal Album (2023 Edit)'
        short='Outliars & Hyppocrates'; full='Outliars and Hyppocrates: a fun fact about apples'
        blue='“Blue Velvet” Reboot Starring Tom Waits (Suburbia Overture 2024 edit)'
        titles=['Suburbia Overture',short]+['Other song '+str(i) for i in range(8)]
        for i,name in enumerate(titles,1):
            key='t'+str(i)
            self.recordings[key]=recording(key,blue if i==1 else full if i==2 else name,'Will Wood',**{'release-count':0})
            self.song('Will',key+'.flac',album,'Will Wood',name,key,f'{i}/10')
            if i>1:
                second=key+'-b'
                self.recordings[second]={**self.recordings[key],'id':second}
                self.alternatives[key]=[key,second]
        before=sort.file_manifest(self.inbox/'Will')
        group,plan=self.preview()
        receipt=mixie.test_album_plan(plan,group,commit=True,auto=True,preserve_staged_backup=False)
        output={tag.read_track_metadata(Path(v['destination']))['title'][0] for v in receipt.input_map.values()}
        self.assertEqual({blue,full,*titles[2:]},output)
        self.assertEqual(before,sort.file_manifest(self.inbox/'Will'))

    def existing_purchase(self, *, artist='Caravan Palace', album_artist=None):
        self.release('parent','Panic','Caravan Palace',['Queens','Dramophone','Sydney'])
        p=self.song('Store','Dramophone.flac','Panic','Caravan Palace','Dramophone','parent-2','2/3')
        folder=self.library/'Caravan Palace'/'Panic'
        other=make_audio(folder/'02 - Dramophone.flac',album='Panic',title='Dramophone',artist=artist,tracknumber=2)
        h=FLAC(other)
        if album_artist: h['albumartist']=album_artist
        h['owner_annotation']='hold this exact note'
        h.save()
        (folder/'cover.png').write_bytes(self.cover['data'])
        return p,other

    def test_repeat_purchase_rebuilds_only_missing_metadata_and_art_then_archives(self):
        layout.activate(self.backup)
        src,existing=self.existing_purchase()
        before=existing.read_bytes()
        group,plan=self.preview()
        mixie.test_album_plan(plan,group,auto=True,preserve_staged_backup=False)
        self.assertEqual(before,existing.read_bytes())
        self.ingest()
        self.assertEqual([],mixie.load_review_queue(),self.log.getvalue())
        h=FLAC(existing)
        self.assertEqual(['Caravan Palace'],h['albumartist'])
        self.assertEqual({3},tag.get_track_totals(tag.read_track_metadata(existing)))
        self.assertEqual(['hold this exact note'],h['owner_annotation'])
        self.assertEqual(1,len([p for p in h.pictures if p.type==3]))
        originals=list(self.script.rglob('0000.original'))
        self.assertFalse(originals)
        current, = (self.backup/'Library').rglob('*.zip')
        self.assertEqual(sort.zip_manifest(current)[existing.name], sort.file_checksum(existing).hex())
        self.assertEqual(0,len(list((self.backup/'Originals').rglob('*.zip'))))
        self.assertFalse(layout.audit(self.backup,deep=True)['unbound_zips'])
        self.assertFalse(src.exists())

    def test_unrelated_existing_artist_is_a_specific_credit_conflict(self):
        src,existing=self.existing_purchase(artist='Other Performer')
        before=existing.read_bytes()
        group,plan=self.preview()
        with self.assertRaisesRegex(ValueError,"decoded audio matches.*library artist.*Other Performer.*Caravan Palace"):
            mixie.test_album_plan(plan,group,auto=True,preserve_staged_backup=False)
        self.assertEqual(before,existing.read_bytes())
        self.assertTrue(src.exists())

    def test_same_purchase_on_eighteen_track_edition_respects_complete_fourteen_track_library(self):
        album, artist = 'Panic', 'Caravan Palace'
        songs = ['Album Song '+str(n) for n in range(1,19)]
        songs[8] = 'Dramophone'
        self.release('with-bonus',album,artist,songs)
        self.song('Store','Dramophone.flac',album,artist,'Dramophone','with-bonus-9','9/18')
        library = self.library/artist/album
        for n,title in enumerate(songs[:14],1):
            make_audio(library/f'{n:02d} - {title}.flac',album=album,artist=artist,albumartist=artist,
                       title=title,tracknumber=str(n) if n==9 else f'{n}/14')
        (library/'cover.png').write_bytes(self.cover['data'])
        before = sort.file_manifest(library)
        group, plan = self.preview()
        self.assertEqual(18,plan['release_totals']['album_total'])
        mixie.test_album_plan(plan,group,auto=True,commit=False,preserve_staged_backup=False)
        self.assertEqual(before,sort.file_manifest(library))
        mixie.test_album_plan(plan,group,auto=True,commit=True,preserve_staged_backup=False)
        target = library/'09 - Dramophone.flac'
        self.assertEqual({14},tag.get_track_totals(tag.read_track_metadata(target)))
        after = sort.file_manifest(library)
        self.assertEqual({n for n in before if n.endswith('.flac')},{n for n in after if n.endswith('.flac')})
        self.assertIn('track_total = 14',self.log.getvalue())
        self.assertEqual([target.name],[n for n in before if before[n]!=after[n]])

    def test_incomplete_owned_disc_does_not_borrow_unconfirmed_bonus_total(self):
        def track(title,total):
            return {'title':(title,),'album':('Parent',),'track_number':('1',),
                    'track_total':(str(total),) if total else ()}
        songs={(1,1):(None,track('First Song',14)),(1,3):(None,track('Third Song',None))}
        remote={(1,1):{'title':'First Song'},(1,3):{'title':'Third Song'}}
        self.assertEqual(set(),purchase._occupied_track_totals((1,3),songs,remote,track('Third Song',18)))
        self.assertEqual({14},purchase._occupied_track_totals((1,3),songs,remote,track('Third Song',14)))

    def test_historical_snapshot_pin_blocks_existing_tag_replacement_in_preview(self):
        src,existing=self.existing_purchase()
        before=existing.read_bytes()
        group,plan=self.preview()
        archive_row={'library_root':str(existing.parent),'library_hashes':{existing.name:sort.file_checksum(existing).hex()}}
        with patch.object(finalizer,'_state',return_value={'finalized':{},'completed':{'x':{'albums':[archive_row]}},'active':None}):
            with self.assertRaisesRegex(ValueError,'receipt protects.*album_artist'):
                mixie.test_album_plan(plan,group,auto=True,preserve_staged_backup=False)
        self.assertEqual(before,existing.read_bytes())

    def test_library_repair_rolls_back_if_post_commit_verification_fails(self):
        src,existing=self.existing_purchase()
        group,plan=self.preview()
        before=sort.file_manifest(existing.parent)
        with patch.object(purchase,'preserved',side_effect=RuntimeError('late inspection failed')):
            with self.assertRaisesRegex(RuntimeError,'late inspection failed'):
                mixie.test_album_plan(plan,group,auto=True,commit=True,preserve_staged_backup=False)
        self.assertEqual(before,sort.file_manifest(existing.parent))
        self.assertTrue(src.is_file())

    def test_offline_inspection_compares_sources_without_changing_queue_or_files(self):
        src,existing=self.existing_purchase()
        sort.sort_inbox()
        group,=tag.group_staged_albums().values()
        issue=mixie._album_issue(group)
        mixie.save_review_queue([issue])
        q=(self.script/'.needs_review.json').read_bytes()
        before=sort.file_manifest(self.library)
        with patch.object(sys,'argv',['mixie.py','--inspect-pending','Panic']), patch.object(lookup,'_musicbrainz_call',side_effect=AssertionError('offline')):
            mixie.main()
        self.assertIn('Audio identical',self.log.getvalue())
        self.assertIn('album_artist:',self.log.getvalue())
        self.assertEqual(q,(self.script/'.needs_review.json').read_bytes())
        self.assertEqual(before,sort.file_manifest(self.library))
