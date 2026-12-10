"""Follow a named recording across releases, a listened cue track, and a repeat purchase."""
from contextlib import redirect_stdout
from copy import deepcopy
from io import StringIO
from pathlib import Path
import hashlib
import json
import struct
import subprocess
import sys
import tempfile
import wave
from unittest.mock import patch

from mutagen.flac import FLAC, Picture
import audio
import lookup
import mixie
import mixie_album_purchase as purchase
import mixie_archive_layout as layout
import mixie_edition_labels as editions
import sort
import tag
from support import WorkspaceCase
import test_source_evidence as previous
from test_final_metadata_stabilization import _ProviderCase
from test_recording_tag_corrections import recording


def encoded(path, samples, rate=44100):
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp)/'fixture.wav'
        with wave.open(str(wav),'wb') as output:
            output.setnchannels(2)
            output.setsampwidth(2)
            output.setframerate(rate)
            output.writeframes(samples)
        subprocess.run(['ffmpeg','-nostdin','-v','error','-i',str(wav),'-c:a','flac','-y',str(path)],
                       check=True,timeout=15)
    return path


def stereo_signal(frames):
    values = [(i*137 % 20000)-9800 for i in range(251)]
    cycle = b''.join(struct.pack('<hh',v,-v) for v in values)
    return (cycle*((frames+250)//251))[:frames*4]


class PaddingTests(WorkspaceCase):
    def test_edge_padding_is_exact_across_chunks_and_stereo_boundaries(self):
        # Whole frames with a silent channel can contain leading/trailing zero bytes.
        signal = struct.pack('<hh',0,256)+stereo_signal(40017)+bytes(40000*4)+stereo_signal(173)+struct.pack('<hh',256,0)
        left = encoded(self.stage/'purchase.flac',bytes(8*4)+signal+bytes(9*4))
        right = encoded(self.stage/'library.flac',bytes(8*4)+signal+bytes((9+52920)*4))
        before = sort.file_manifest(self.stage)
        c = purchase.compare_recordings(left,right)
        self.assertEqual('edge_silence',c['kind'])
        self.assertEqual(([8,9],[8,52929]),(c['purchase_edges'],c['library_edges']))
        self.assertEqual(len(signal)//4,c['core_frames'])
        self.assertEqual(before,sort.file_manifest(self.stage))
        self.assertFalse(purchase.same_recording_bytes(left,right))

    def test_duration_match_gain_one_sample_internal_gap_and_resampling_do_not_count(self):
        sig=stereo_signal(4410)
        left=encoded(self.stage/'source.flac',sig+bytes(20*4)+sig)
        for i, revised in enumerate((sig+bytes(21*4)+sig, sig+bytes(20*4)+sig[:-4]+bytes(4),
                                     sig[:400]+struct.pack('<hh',1,0)+sig[404:]+bytes(20*4)+sig)):
            alt=encoded(self.stage/f'changed{i}.flac',revised)
            self.assertEqual('different',purchase.compare_recordings(left,alt)['kind'])
        alt=encoded(self.stage/'other rate.flac',sig+bytes(20*4)+sig,48000)
        self.assertEqual('different',purchase.compare_recordings(left,alt)['kind'])

    def test_all_silence_and_long_intentional_pauses(self):
        a=encoded(self.stage/'a.flac',bytes(44100*4))
        b=encoded(self.stage/'b.flac',bytes(88200*4))
        self.assertEqual('different',purchase.compare_recordings(a,b)['kind'])
        tone=stereo_signal(44100)
        a=encoded(a,tone)
        b=encoded(b,bytes(4*44100*4)+tone)
        self.assertEqual('different',purchase.compare_recordings(a,b)['kind'])


class EditionTests(_ProviderCase):
    named = previous.DeckEvidenceTests.named
    identify = previous.DeckEvidenceTests.identify
    release = previous.DeckEvidenceTests.release
    song = previous.DeckEvidenceTests.song
    ripped = previous.DeckEvidenceTests.ripped
    preview = previous.DeckEvidenceTests.preview
    ingest = previous.DeckEvidenceTests.ingest

    def setUp(self):
        super().setUp()
        self.names, self.alternatives = {}, {}
        self.log = StringIO()
        self.stack.enter_context(redirect_stdout(self.log))
        self.stack.enter_context(patch.dict(mixie.os.environ,{'MIXIE_GUI_REVIEW':'1','MIXIE_VERBOSE':'1'}))
        self.stack.enter_context(patch.object(mixie,'_nominate_named_album_releases',side_effect=self.named))
        self.stack.enter_context(patch.object(mixie,'_catalog_genre_hint',return_value=None))
        (self.script/'.mixie-import-first.json').write_text('{"version":1,"mode":"verified_library_first"}')

    def stage_queue(self):
        sort.sort_inbox()
        group, = tag.group_staged_albums().values()
        issue=mixie._album_issue(group)
        issue['source_fingerprint']=mixie.review_fingerprint(issue)
        mixie.save_review_queue([issue])
        return group

    def confirmed_cue(self, titles, supplied='No Doubt About It'):
        split=21 if len(titles)==38 else len(titles)//2
        paths=self.ripped([titles[:split],titles[split:]])
        for p in paths:
            h=FLAC(p)
            h['artist']=['ABBA','ABBA']
            h.pop('albumartist',None)
            h.save()
        self.recordings['rip'+str(len(titles))]['title']='When You Danced With Me'
        group=self.stage_queue()
        chosen=next(Path(p['path']) for p in group['tracks'] if Path(p['path']).stem==supplied)
        args=['mixie.py','--confirm-cue-track',group['album'],chosen.name,
              sort.file_checksum(chosen).hex(),supplied,'When You Danced With Me']
        return paths,group,chosen,args

    def test_listened_file_is_bound_to_the_cue_and_38_file_import_archives_without_wrong_id(self):
        layout.activate(self.backup)
        names=[f'Collection Song {n}' for n in range(37)]+['No Doubt About It']
        paths,group,chosen,args=self.confirmed_cue(names)
        for n in range(10,38):
            key='rip'+str(n)
            self.recordings[key+'b']=dict(self.recordings[key],id=key+'b')
            self.alternatives[key]=[key,key+'b']
        expected = sort.file_manifest(self.inbox/'Rip')
        queue=(self.script/'.needs_review.json').read_bytes()
        with patch.object(sys,'argv',args):
            mixie.main()
            mixie.main()
        self.assertEqual(1,len(list((self.script/'.mixie_state/cue-confirmations').glob('*.json'))))
        self.assertEqual(expected,sort.file_manifest(self.inbox/'Rip'))
        self.assertEqual(queue,(self.script/'.needs_review.json').read_bytes())
        with patch.object(lookup,'discover_release_candidates',side_effect=AssertionError('unnecessary edition enumeration')):
            stats=mixie.retry_pending_albums(preview_only=False,allow_source_cleanup=True)
            self.assertEqual(1,stats['verified'],self.log.getvalue())
        self.assertEqual([],mixie.load_review_queue(),self.log.getvalue())
        files=list(self.library.rglob('*.flac'))
        self.assertEqual(38,len(files))
        target=next(f for f in files if 'No Doubt About It' in f.name)
        tags=FLAC(target)
        self.assertEqual(['No Doubt About It'],tags['title'])
        self.assertEqual(['ABBA'],tags['artist'])
        self.assertEqual(17,int(tag.parse_track_number(tag.read_track_metadata(target)['track_number'])[0]))
        self.assertNotIn('musicbrainz_trackid',tags)
        self.assertFalse(any('When You Danced' in p.name for p in files))
        self.assertFalse(layout.audit(self.backup,deep=True)['unbound_zips'])
        self.assertEqual(1,len(list((self.backup/'Originals').rglob('*.zip'))))

    def test_confirmation_does_not_authorize_wrong_bytes_a_different_fingerprint_or_another_track(self):
        paths,group,chosen,args=self.confirmed_cue(['A Long Song','Another Long Song','No Doubt About It'])
        with patch.object(sys,'argv',args[:4]+['f'*64]+args[5:]):
            with self.assertRaisesRegex(ValueError,'SHA-256'):
                mixie.main()
        with patch.object(sys,'argv',args):
            mixie.main()
        self.recordings['rip3']['title']='Another Unrelated Recording'
        self.clear_caches()
        with self.assertRaisesRegex(ValueError,'Another Unrelated Recording'):
            mixie.preview_album(group,'DISPOSABLE-OFFLINE-TEST-KEY',auto_mode=True)
        self.recordings['rip3']['title']='When You Danced With Me'
        self.recordings['rip1']['title']='A Different Song'
        self.clear_caches()
        with self.assertRaisesRegex(ValueError,'A Different Song'):
            mixie.preview_album(group,'DISPOSABLE-OFFLINE-TEST-KEY',auto_mode=True)
        self.assertFalse(list(self.library.rglob('*.flac')))

    def test_changed_confirmation_or_source_cannot_apply_to_another_snapshot(self):
        paths,group,chosen,args = self.confirmed_cue(['Little River','Another River','No Doubt About It'])
        with patch.object(sys,'argv',args):
            mixie.main()
        receipt,=(self.script/'.mixie_state/cue-confirmations').glob('*.json')
        original=receipt.read_bytes()
        altered=json.loads(original)
        altered['position']=1
        receipt.write_text(json.dumps(altered))
        with self.assertRaisesRegex(ValueError,'pinned contents'):
            mixie.preview_album(group,'DISPOSABLE-OFFLINE-TEST-KEY',auto_mode=True)
        receipt.write_bytes(original)
        artist=FLAC(chosen)
        artist['private_note']='new bytes'
        artist.save()
        with patch.object(sys,'argv',args), self.assertRaisesRegex(ValueError,'changed|SHA-256'):
            mixie.main()
        self.assertFalse(list(self.library.rglob('*.flac')))

    def named_edit(self):
        album='The Normal Album (2023 Edit)'
        printed=['Suburbia Overture','Second Sight Seer',"Laplace's Angel",'I/Me/Myself','Well, Better Than the Alternative',
                 'Outliars & Hyppocrates','Black Box Warrior','Marsha, Thank You for the Dialectics, But I Need You to Leave',
                 'Love Me Normally (2018 Mix)','Memento Mori']
        canonical=['A New Title (Suburbia Overture 2024 edit)','The Second Song (2024 edit)',
                   'A Retitled Song (Laplace’s Angel 2024 edit)','I / Me / Myself (2024 edit)',
                   'Well, Better Than the Alternative (Better Alternative edit)','I Lied About the Apple Thing (Skeleton‐Bones edition)',
                   'A New Seventh Title (2024 edit)','A New Eighth Title (Marsha 2024 edit)','Love, Me Normally',
                   'A Different Finale (Memento Mori 2024 edit)']
        self.release('named','The Normal Album','Will Wood',printed)
        self.releases['named']['disambiguation']='2023 edit'
        for n, (local,name) in enumerate(zip(printed,canonical),1):
            key='named-'+str(n)
            rec=self.recordings[key]
            rec['title']=name
            self.releases['named']['medium-list'][0]['track-list'][n-1]['recording']['title']=name
            work={'type':'performance','work':{'id':'work-'+str(n)}}
            rec['work-relation-list']=[work]
            if n not in (1,9):
                alt=key+'original'
                other=local if n!=6 else 'Outliars and Hyppocrates: a fun fact about apples'
                if n==2: other='2econd 2ight 2eer (that was fun, goodbye.)'
                self.recordings[alt]=recording(alt,other,'Will Wood',**{'release-count':0,'work-relation-list':[work]})
                self.alternatives[key]=[alt,key]
            self.song('Will Wood',f'{n}.flac',album,'Will Wood',local,key,f'{11-n}/10')
        return printed,canonical

    def test_credited_names_use_full_named_edition_and_preserve_2018_mix(self):
        printed,canonical=self.named_edit()
        group=self.stage_queue()
        original=sort.file_manifest(self.inbox/'Will Wood')
        plan=mixie.preview_album(group,'DISPOSABLE-OFFLINE-TEST-KEY',auto_mode=True)
        self.assertEqual(['named'],plan.get('_label_edition_ids'),self.log.getvalue())
        receipt=mixie.test_album_plan(plan,group,auto=True,commit=True,preserve_staged_backup=False)
        actual={tag.read_track_metadata(Path(v['destination']))['title'][0] for v in receipt.input_map.values()}
        self.assertEqual(set(canonical[:8]+[printed[8],canonical[9]]),actual)
        for rel, row in receipt.input_map.items():
            track = tag.read_track_metadata(Path(row['destination']))
            self.assertEqual(int(Path(rel).stem),int(tag.parse_track_number(track['track_number'])[0]))
        self.assertEqual(original,sort.file_manifest(self.inbox/'Will Wood'))
        self.assertEqual(['named'],receipt.evidence['source_confidence']['printed_title_editions'])
        self.assertIn('recording_on_named_edition',{r['basis'] for r in receipt.evidence['recording_tag_corrections']})

    def test_edition_bridge_requires_exact_edition_two_anchors_and_compatible_recordings(self):
        self.named_edit()
        group=self.stage_queue()
        by_path={}
        audits=audio.audit_tracks([Path(r['path']) for r in group['tracks']],'DISPOSABLE-OFFLINE-TEST-KEY',cache={})
        for a in audits: by_path[Path(a['path']).resolve()]=a
        self.assertTrue(editions.edition_labels(group,by_path,['named'])[0])
        self.assertFalse(editions.edition_labels(dict(group,album='The Normal Album (2021 Edit)'),by_path,['named'])[0])
        fewer=deepcopy(by_path)
        lone=next(k for k in fewer if k.name=='9.flac')
        fewer[lone]['status']='needs_review'
        self.assertFalse(editions.edition_labels(group,fewer,['named'])[0])
        for text in ('An unrelated song','Outliars & Hyppocrates (live)','Outliars & Hyppocrates (instrumental)'):
            changed=deepcopy(by_path)
            sixth=next(p for p in changed if p.name=='6.flac')
            rec=changed[sixth]['evidence']['recordings']['named-6original']
            rec['title']=text
            if text=='An unrelated song': rec['work-relation-list']=[]
            self.assertFalse(editions.edition_labels(group,changed,['named'])[0],text)

        local = 'Love Me Normally (2018 Mix)'
        reference = {'id':'song','title':local}
        alternate = {'id':'alternate','title':'Love Me Normally (2024 Mix)'}
        self.assertIsNone(editions._candidate_labels(local,{'song':reference,'alternate':alternate},'song',local,group['album']))
        self.assertIsNone(editions._candidate_labels(local,{'song':alternate},'song',alternate['title'],group['album']))
        generic = dict(reference,title='Love Me Normally (Mix)')
        self.assertEqual(local,editions._candidate_labels(local,{'song':generic},'song',local,group['album']))
        # Only ambiguous alternative names should require the optional relations request.
        remote = {'id':'recording-id','work-relation-list':[{'type':'performance','work':{'id':'work-id'}}]}
        with patch.object(lookup,'_musicbrainz_call',return_value={'recording':remote}) as provider:
            lookup.get_recording_work_relations.cache_clear()
            self.assertEqual({'work-id'},editions._work_ids({'id':'recording-id'}))
            self.assertEqual({'work-id'},editions._work_ids({'id':'recording-id'}))
            provider.assert_called_once_with(lookup.musicbrainzngs.get_recording_by_id,'recording-id',includes=['work-rels'])
            self.assertEqual(set(),editions._work_ids({'id':'another-recording'}))

    def test_edge_padded_purchase_keeps_14_track_album_and_archives_separate_source(self):
        layout.activate(self.backup)
        names=['Album song '+str(i) for i in range(1,19)]
        names[8]='Dramophone'
        self.release('bonus','Panic','Caravan Palace',names)
        src=self.song('Purchase','Dramophone.flac','Panic','Caravan Palace','Dramophone','bonus-9','9/14')
        directory=self.library/'Caravan Palace'/'Panic'
        directory.mkdir(parents=True)
        (directory/'cover.png').write_bytes(self.cover['data'])
        signal=stereo_signal(44100*2)
        encoded(src,signal)
        with_art=FLAC(src)
        for k,v in [('title','Dramophone'),('artist','Caravan Palace'),('albumartist','Caravan Palace'),
                    ('album','Panic'),('tracknumber','9/14')]: with_art[k]=v
        with_art.save()
        for n,name in enumerate(names[:14],1):
            path=directory/f'{n:02d} - {name}.flac'
            encoded(path,signal+(bytes(52920*4) if n==9 else b''))
            h=FLAC(path)
            for k,v in [('title',name),('artist','Caravan Palace'),('albumartist','Caravan Palace'),
                        ('album','Panic'),('tracknumber',f'{n:02d}'),('tracktotal','14'),('owner_note','keep')]: h[k]=v
            pic=Picture()
            pic.type=3;pic.mime=self.cover['mime'];pic.data=self.cover['data'];h.add_picture(pic);h.save()
        before=sort.file_manifest(directory)
        purchase_before=sort.file_checksum(src).hex()
        group=self.stage_queue()
        with patch.object(sys,'argv',['mixie.py','--inspect-pending','Panic']):
            mixie.main()
        self.assertIn('only leading/trailing digital silence differs',self.log.getvalue())
        # An independently mapped 18-track release led discovery. The library's full 14-song
        # sequence can nominate a standard edition. Its target must reference the acoustic ID.
        self.release('standard','Panic','Caravan Palace',names[:14])
        catalog=self.releases['standard']['medium-list'][0]['track-list']
        catalog[8]['recording']['id']='bonus-9'
        self.clear_caches()
        with patch.object(lookup,'find_exact_album_releases',return_value=['standard']) as find:
            plan=mixie.preview_album(group,'DISPOSABLE-OFFLINE-TEST-KEY',auto_mode=True)
            self.assertEqual(14,plan['release_totals']['album_total'],self.log.getvalue())
            self.assertIn('standard',plan['compatible_ids'])
            self.assertIn('track_count',find.call_args.kwargs)
            stats=mixie.retry_pending_albums(preview_only=True,album_names=['Panic'])
            self.assertEqual(1,stats['verified'],self.log.getvalue())
            self.ingest()
        self.assertEqual([],mixie.load_review_queue(),self.log.getvalue())
        self.assertTrue(all(sort.file_checksum(directory/name).hex()==value for name,value in before.items()))
        self.assertFalse(layout.audit(self.backup,deep=True)['unbound_zips'])
        import zipfile
        with zipfile.ZipFile(next((self.backup/'Originals').rglob('*.zip'))) as z:
            archived=next(k for k in z.namelist() if k.endswith('/Dramophone.flac'))
            self.assertEqual(purchase_before,hashlib.sha256(z.read(archived)).hexdigest())
